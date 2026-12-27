"""Allow the chats of chosen Telegram folders (TELEGRAM_ALLOWED_FOLDERS).

A folder is read once per account at startup and again when Telegram reports
that folders changed. After a failed read the next access check schedules
a background retry. Refreshes are coalesced per account: one
messages.getDialogFilters call is in flight, updates that arrive during it
queue a single follow-up, and reads are spaced by _REFRESH_MIN_INTERVAL.
A FloodWait is reported through the process floodgate. Until an account's
folders load, or when they cannot be read, no chat is allowed through a folder.

Only chats added to a folder by name count: its pinned and included chats, minus
its excluded ones. Chat-type rules (contacts, groups, channels, bots) are not
expanded, and a folder that hides chats by muted, read or archived state allows
nothing, because that state changes between calls and the membership could not
be checked when a tool runs.

Log messages are constant literals: they never carry a folder ID, title or chat.
"""

import asyncio
import logging
import os
import re
import time
from functools import lru_cache
from typing import Any, Iterable, Optional

from telethon import events, functions, types, utils
from telethon.errors import FloodPremiumWaitError, FloodWaitError

ENV_NAME = "TELEGRAM_ALLOWED_FOLDERS"

logger = logging.getLogger("telegram_mcp")

_FOLDER_ID_RE = re.compile(r"[1-9]\d*")
# Rules that add every chat of a type. Expanding them would need the account's
# whole dialog list on every check, so only chats added by name are allowed.
_TYPE_RULES = ("contacts", "non_contacts", "groups", "broadcasts", "bots")
# Rules that hide chats by state that changes between calls.
_STATE_RULES = ("exclude_muted", "exclude_read", "exclude_archived")
_FOLDER_UPDATES = (types.UpdateDialogFilter, types.UpdateDialogFilters)
_FLOOD_ERRORS = (FloodWaitError, FloodPremiumWaitError)
# One messages.getDialogFilters per account per second. A burst of folder
# updates collapses into the in-flight read plus at most one follow-up;
# spacing them further would only delay the allowlist after a single edit.
_REFRESH_MIN_INTERVAL = 1.0
# Breaker key for this background read. It is not an MCP tool name, so the
# flood is charged to the folder refresh rather than to an unrelated tool.
_REFRESH_OPERATION = "refresh_allowed_folders"

# Marked chat IDs allowed through folders, per account label.
_members: dict[str, frozenset[int]] = {}
# Bumped on every reload so a slower, older read never overwrites a newer one.
_generations: dict[str, int] = {}
# Per account: one read in flight, one queued follow-up, and the earliest
# monotonic time the next read may start.
_refreshing: dict[str, bool] = {}
_refresh_dirty: dict[str, bool] = {}
_refresh_not_before: dict[str, float] = {}
# Only failed reads need a retry. A successfully loaded folder may be empty.
_failed_reads: dict[str, Any] = {}
_retries: dict[str, asyncio.Task] = {}


def configured_folder_ids(raw: Optional[str] = None) -> Optional[frozenset[int]]:
    """Folder IDs listed in TELEGRAM_ALLOWED_FOLDERS, or None when it is unset or blank.

    IDs are the ones list_folders returns. An entry that is not a positive
    integer matches no folder; when no entry is valid the setting still applies
    and allows no chat, so a typo never turns the limit off.
    """
    if raw is None:
        raw = os.getenv(ENV_NAME)
    if raw is None or not raw.strip():
        return None
    return _parse_folder_ids(raw)


@lru_cache(maxsize=1)
def _parse_folder_ids(raw: str) -> frozenset[int]:
    """Parse once per value: every chat check reads the setting, the warning runs once."""
    folder_ids: set[int] = set()
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        if _FOLDER_ID_RE.fullmatch(token):
            folder_ids.add(int(token))
        else:
            logger.error(
                "TELEGRAM_ALLOWED_FOLDERS has an entry that is not a positive folder ID; "
                "it matches no folder"
            )
    return frozenset(folder_ids)


def is_configured() -> bool:
    return configured_folder_ids() is not None


def allowed_chat_ids(account: Optional[str]) -> frozenset[int]:
    """Chats allowed through folders for an account label.

    Without a label (a call outside any account, or a single-account server) the
    chats of every loaded account apply, as TELEGRAM_ALLOWED_CHAT_IDS does.
    """
    if account is not None:
        if account in _failed_reads:
            _schedule_retry(account)
        return _members.get(account, frozenset())
    for label in tuple(_failed_reads):
        _schedule_retry(label)
    return frozenset().union(*_members.values())


def _schedule_retry(label: str) -> None:
    """Checks share a retry without invalidating a read like a folder edit would."""
    if label in _retries or _refreshing.get(label):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # A synchronous check can only use already loaded members.

    async def retry() -> None:
        # A folder update may have started or completed a refresh in the meantime.
        if label in _failed_reads and not _refreshing.get(label):
            await refresh(label, _failed_reads[label])

    task = loop.create_task(retry())
    _retries[label] = task
    task.add_done_callback(lambda _: _retries.pop(label, None))


def _peer_id(peer: Any, self_id: Optional[int]) -> Optional[int]:
    if isinstance(peer, types.InputPeerSelf):
        return self_id
    try:
        return utils.get_peer_id(peer)
    except (TypeError, ValueError):
        return None


def _needs_self_id(folders: Iterable[Any]) -> bool:
    return any(
        isinstance(peer, types.InputPeerSelf)
        for folder in folders
        for field in ("include_peers", "pinned_peers", "exclude_peers")
        for peer in getattr(folder, field, None) or ()
    )


def _selected_folders(filters: Iterable[Any], wanted: frozenset[int]) -> list[Any]:
    return [
        folder
        for folder in filters
        if isinstance(folder, (types.DialogFilter, types.DialogFilterChatlist))
        and folder.id in wanted
    ]


def folder_members(
    filters: Iterable[Any], wanted: frozenset[int], self_id: Optional[int] = None
) -> frozenset[int]:
    """Marked IDs of the chats added by name to the wanted folders."""
    selected = _selected_folders(filters, wanted)
    if len({folder.id for folder in selected}) < len(wanted):
        logger.error(
            "TELEGRAM_ALLOWED_FOLDERS names a folder this account does not have; "
            "it allows no chat"
        )
    members: set[int] = set()
    for folder in selected:
        if any(getattr(folder, rule, False) for rule in _STATE_RULES):
            logger.error(
                "A folder in TELEGRAM_ALLOWED_FOLDERS hides muted, read or archived "
                "chats; that cannot be checked per call, so the folder allows no chat"
            )
            continue
        if any(getattr(folder, rule, False) for rule in _TYPE_RULES):
            logger.error(
                "A folder in TELEGRAM_ALLOWED_FOLDERS includes chat types such as "
                "contacts or groups; only chats added to it by name are allowed"
            )
        excluded = {
            _peer_id(peer, self_id) for peer in getattr(folder, "exclude_peers", None) or ()
        }
        for peer in (
            *(getattr(folder, "pinned_peers", None) or ()),
            *(getattr(folder, "include_peers", None) or ()),
        ):
            chat_id = _peer_id(peer, self_id)
            if chat_id is not None and chat_id not in excluded:
                members.add(chat_id)
    return frozenset(members)


def _queue_refresh(label: str) -> None:
    """Coalesce a burst into one follow-up and stop trusting the old chats."""
    _refresh_dirty[label] = True
    # The read already in flight captured an older generation. Bumping it
    # here drops that result so a removed chat cannot stay allowed.
    _generations[label] = _generations.get(label, 0) + 1
    _members[label] = frozenset()


async def _pause_before_refresh(label: str) -> None:
    delay = _refresh_not_before.get(label, 0.0) - time.monotonic()
    if delay > 0:
        await asyncio.sleep(delay)


def _defer_after_flood(label: str, error: Exception) -> None:
    """Keep the next read at or beyond Telegram's wait, and the minimum gap."""
    seconds = float(getattr(error, "seconds", None) or 0)
    earliest = time.monotonic() + max(_REFRESH_MIN_INTERVAL, seconds)
    if earliest > _refresh_not_before.get(label, 0.0):
        _refresh_not_before[label] = earliest


def _report_flood(label: str, error: Exception) -> None:
    """Record the wait on this account's floodgate, as other direct RPCs do."""
    # Imported lazily: runtime imports this module while it is still loading.
    from telegram_mcp import runtime

    runtime._record_account_flood(
        _REFRESH_OPERATION,
        label,
        getattr(error, "seconds", None) or 0,
        error=error,
    )


def _log_unreadable() -> None:
    logger.error(
        "Could not read Telegram folders for TELEGRAM_ALLOWED_FOLDERS; "
        "the account's folders allow no chat until they load"
    )


async def _load_members(label: str, client: Any) -> None:
    """Read one account's folder chats. On failure the account keeps none."""
    wanted = configured_folder_ids()
    if wanted is None:
        _members.pop(label, None)
        _failed_reads.pop(label, None)
        return
    generation = _generations.get(label, 0) + 1
    _generations[label] = generation
    # Fail closed while loading: a folder edit may have removed chats.
    _members[label] = frozenset()
    try:
        result = await client(functions.messages.GetDialogFiltersRequest())
        filters = list(getattr(result, "filters", result))
        self_id = None
        if _needs_self_id(_selected_folders(filters, wanted)):
            self_id = utils.get_peer_id(await client.get_me(input_peer=True))
        members = folder_members(filters, wanted, self_id)
        if _generations.get(label) == generation:
            _members[label] = members
            _failed_reads.pop(label, None)
    except Exception as error:
        if isinstance(error, _FLOOD_ERRORS):
            _report_flood(label, error)
            _defer_after_flood(label, error)
        _failed_reads[label] = client
        _log_unreadable()


async def refresh(label: str, client: Any) -> None:
    """Reload one account's folder chats; on any failure the account gets none.

    Bursts share one in-flight read. A change that arrives while that read or
    its spacing wait is running queues one follow-up, not another call per event.
    """
    if configured_folder_ids() is None:
        _members.pop(label, None)
        _failed_reads.pop(label, None)
        _refresh_dirty.pop(label, None)
        return
    if _refreshing.get(label):
        _queue_refresh(label)
        return

    _refreshing[label] = True
    _members[label] = frozenset()
    try:
        while True:
            await _pause_before_refresh(label)
            # This read covers every update that arrived while we waited.
            _refresh_dirty[label] = False
            _refresh_not_before[label] = time.monotonic() + _REFRESH_MIN_INTERVAL
            await _load_members(label, client)
            if not _refresh_dirty.get(label):
                return
    finally:
        _refreshing[label] = False


async def install(label: str, client: Any) -> None:
    """Load an account's folder chats and reload them when Telegram reports a change."""
    if not is_configured():
        return

    async def _on_folder_update(update: Any) -> None:
        await refresh(label, client)

    client.add_event_handler(_on_folder_update, events.Raw(types=_FOLDER_UPDATES))
    await refresh(label, client)
