"""TELEGRAM_ALLOWED_FOLDERS limits chat access to chosen Telegram folders (issue #416)."""

import asyncio
import logging

import pytest
from telethon import events
from telethon.tl import functions, types

from telegram_mcp import folder_allowlist, runtime
from telegram_mcp.runtime import check_chat_access, is_chat_allowed, is_chat_allowlist_enabled

ALICE = types.InputPeerUser(user_id=111, access_hash=1)
BOB = types.InputPeerUser(user_id=222, access_hash=2)
GROUP = types.InputPeerChat(chat_id=333)
CHANNEL = types.InputPeerChannel(channel_id=1234567890, access_hash=4)
SELF_ID = 999


def title(text):
    return types.TextWithEntities(text=text, entities=[])


def folder(folder_id, include=(), pinned=(), exclude=(), **flags):
    return types.DialogFilter(
        id=folder_id,
        title=title(f"F{folder_id}"),
        pinned_peers=list(pinned),
        include_peers=list(include),
        exclude_peers=list(exclude),
        **flags,
    )


class FakeClient:
    def __init__(self, filters, error=None):
        self.filters = filters
        self.error = error
        self.requests = []
        self.handlers = []

    async def __call__(self, request):
        self.requests.append(request)
        # A real RPC yields. Without that, a burst of updates runs one refresh
        # to completion before the next starts and never exercises coalescing.
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        return types.messages.DialogFilters(filters=list(self.filters))

    async def get_me(self, input_peer=False):
        assert input_peer
        return types.InputPeerUser(user_id=SELF_ID, access_hash=9)

    def add_event_handler(self, callback, event):
        self.handlers.append((callback, event))


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_FOLDERS", raising=False)
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    monkeypatch.setattr(folder_allowlist, "_members", {})
    monkeypatch.setattr(folder_allowlist, "_generations", {})
    monkeypatch.setattr(folder_allowlist, "_refreshing", {})
    monkeypatch.setattr(folder_allowlist, "_refresh_dirty", {})
    monkeypatch.setattr(folder_allowlist, "_refresh_not_before", {})
    monkeypatch.setattr(folder_allowlist, "_failed_reads", {})
    monkeypatch.setattr(folder_allowlist, "_retries", {})
    # Spacing is covered on its own; the rest of these tests stay off the clock.
    monkeypatch.setattr(folder_allowlist, "_REFRESH_MIN_INTERVAL", 0.0)


def as_account(label):
    """Run a check the way with_account does: inside the account's context."""
    return runtime._CURRENT_ACCOUNT.set(label)


def load(label, filters, monkeypatch, folders="7"):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", folders)
    client = FakeClient(filters)
    asyncio.run(folder_allowlist.install(label, client))
    return client


def test_unset_or_blank_setting_changes_nothing(monkeypatch):
    assert folder_allowlist.configured_folder_ids() is None
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "  ")
    assert folder_allowlist.configured_folder_ids() is None
    assert not is_chat_allowlist_enabled()
    assert is_chat_allowed(-1001234567890)

    client = FakeClient([folder(7, include=[ALICE])])
    asyncio.run(folder_allowlist.install("default", client))
    assert client.requests == [] and client.handlers == []


def test_invalid_entries_match_nothing_and_keep_the_limit_on(monkeypatch, caplog):
    folder_allowlist._parse_folder_ids.cache_clear()
    with caplog.at_level(logging.ERROR, logger="telegram_mcp"):
        assert folder_allowlist.configured_folder_ids("Work, 0, -3") == frozenset()
    assert "not a positive folder ID" in caplog.text
    assert "Work" not in caplog.text

    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "Work")
    assert is_chat_allowlist_enabled()
    assert not is_chat_allowed(111)


def test_folder_allows_its_named_chats_only(monkeypatch):
    load(
        "default",
        [
            folder(7, include=[ALICE, GROUP], pinned=[CHANNEL]),
            folder(8, include=[BOB]),
        ],
        monkeypatch,
    )

    token = as_account("default")
    try:
        assert is_chat_allowlist_enabled()
        assert is_chat_allowed(111)
        assert is_chat_allowed(-333)
        assert is_chat_allowed("-1001234567890")
        assert not is_chat_allowed(222)
        # Separate ID namespaces: the group's bare number is not a user.
        assert not is_chat_allowed(333)
        assert "TELEGRAM_ALLOWED_CHAT_IDS" in check_chat_access(222)
    finally:
        runtime._CURRENT_ACCOUNT.reset(token)


def test_folders_combine_with_allowed_chat_ids(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "222,@friends")
    load("default", [folder(7, include=[ALICE])], monkeypatch)

    allowed = runtime.get_effective_allowed_chat_ids()
    assert allowed == {111, 222, "friends"}


def test_saved_messages_and_excluded_peers(monkeypatch):
    client = load(
        "default",
        [folder(7, include=[types.InputPeerSelf(), ALICE, BOB], exclude=[BOB])],
        monkeypatch,
    )

    assert folder_allowlist.allowed_chat_ids("default") == {SELF_ID, 111}
    assert any(isinstance(r, functions.messages.GetDialogFiltersRequest) for r in client.requests)


def test_shared_folder_counts_and_system_filter_is_skipped(monkeypatch):
    shared = types.DialogFilterChatlist(
        id=7, title=title("Shared"), pinned_peers=[], include_peers=[CHANNEL]
    )
    load("default", [types.DialogFilterDefault(), shared], monkeypatch)

    assert folder_allowlist.allowed_chat_ids("default") == {-1001234567890}


def test_type_rules_are_not_expanded(monkeypatch, caplog):
    with caplog.at_level(logging.ERROR, logger="telegram_mcp"):
        load("default", [folder(7, include=[ALICE], groups=True, contacts=True)], monkeypatch)

    assert folder_allowlist.allowed_chat_ids("default") == {111}
    assert "only chats added to it by name" in caplog.text


@pytest.mark.parametrize("rule", ["exclude_muted", "exclude_read", "exclude_archived"])
def test_state_rules_make_the_folder_allow_nothing(monkeypatch, rule):
    load("default", [folder(7, include=[ALICE], **{rule: True})], monkeypatch)

    assert folder_allowlist.allowed_chat_ids("default") == frozenset()
    assert is_chat_allowlist_enabled()
    assert not is_chat_allowed(111)


def test_missing_folder_is_reported_without_its_id(monkeypatch, caplog):
    with caplog.at_level(logging.ERROR, logger="telegram_mcp"):
        load("default", [folder(7, include=[ALICE])], monkeypatch, folders="7,12345")

    assert folder_allowlist.allowed_chat_ids("default") == {111}
    assert "does not have" in caplog.text
    assert "12345" not in caplog.text


def test_read_failure_fails_closed(monkeypatch, caplog):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "7")
    client = FakeClient([folder(7, include=[ALICE])], error=RuntimeError("secret-payload"))

    with caplog.at_level(logging.ERROR, logger="telegram_mcp"):
        asyncio.run(folder_allowlist.install("default", client))

    assert folder_allowlist.allowed_chat_ids("default") == frozenset()
    assert not is_chat_allowed(111)
    assert "Could not read Telegram folders" in caplog.text
    assert "secret-payload" not in caplog.text


def test_access_retries_failed_startup_once_without_allowing_chats_early(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "7")
    client = FakeClient([folder(7, include=[ALICE])], error=OSError())

    async def scenario():
        await folder_allowlist.install("default", client)
        client.error = None
        # A listing can check many chats before the background read even starts.
        for _ in range(10):
            assert not is_chat_allowed(111)
        await asyncio.sleep(0)
        assert _dialog_filter_reads(client) == 2
        assert not is_chat_allowed(111)
        await folder_allowlist._retries["default"]
        assert is_chat_allowed(111)
        assert not is_chat_allowed(222)
        await asyncio.sleep(0)
        assert _dialog_filter_reads(client) == 2

    asyncio.run(scenario())


def test_retry_is_account_scoped_and_stops_after_an_empty_read(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "7")
    work = FakeClient([folder(7)], error=OSError())
    home = FakeClient([folder(7, include=[BOB])], error=OSError())

    async def scenario():
        await folder_allowlist.install("work", work)
        await folder_allowlist.install("home", home)
        assert not folder_allowlist.allowed_chat_ids("work")
        await folder_allowlist._retries["work"]
        assert _dialog_filter_reads(work) == 2
        assert _dialog_filter_reads(home) == 1
        # A second failure can be retried, a valid empty folder cannot.
        work.error = None
        assert not folder_allowlist.allowed_chat_ids("work")
        await folder_allowlist._retries["work"]
        assert not folder_allowlist.allowed_chat_ids("work")
        await asyncio.sleep(0)
        assert _dialog_filter_reads(work) == 3
        assert _dialog_filter_reads(home) == 1

    asyncio.run(scenario())


def test_folder_update_can_satisfy_a_pending_retry(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "7")
    client = FakeClient([folder(7, include=[ALICE])], error=OSError())

    async def scenario():
        await folder_allowlist.install("default", client)
        assert not is_chat_allowed(111)  # Schedules a retry.
        client.error = None
        callback, _ = client.handlers[0]
        # A real edit starts its own read before the retry gets a turn.
        await callback(types.UpdateDialogFilters())
        assert is_chat_allowed(111)
        assert _dialog_filter_reads(client) == 2

    asyncio.run(scenario())


def test_access_retry_waits_for_flood_deadline(monkeypatch):
    from telethon.errors import FloodWaitError

    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "7")
    client = FakeClient(
        [folder(7, include=[ALICE])], error=FloodWaitError(request=None, capture=90)
    )
    real_sleep = asyncio.sleep
    waits = []

    async def fake_sleep(delay):
        if delay > 0:
            waits.append(delay)
            assert _dialog_filter_reads(client) == 1
            assert not is_chat_allowed(111)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def scenario():
        await folder_allowlist.install("default", client)
        client.error = None
        assert not is_chat_allowed(111)
        await folder_allowlist._retries["default"]
        assert is_chat_allowed(111)
        assert _dialog_filter_reads(client) == 2

    asyncio.run(scenario())
    assert waits == [pytest.approx(90, abs=0.1)]


def test_folder_update_reloads_membership(monkeypatch):
    client = load("default", [folder(7, include=[ALICE])], monkeypatch)
    assert len(client.handlers) == 1
    callback, event = client.handlers[0]
    assert isinstance(event, events.Raw)

    client.filters = [folder(7, include=[BOB])]
    asyncio.run(callback(types.UpdateDialogFilter(id=7)))

    assert folder_allowlist.allowed_chat_ids("default") == {222}


def test_older_reload_never_overwrites_a_newer_one(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "7")

    class SlowFirstClient(FakeClient):
        def __init__(self):
            super().__init__([])
            self.release_first = asyncio.Event()
            self.calls = 0

        async def __call__(self, request):
            self.calls += 1
            if self.calls == 1:
                await self.release_first.wait()
                return types.messages.DialogFilters(filters=[folder(7, include=[ALICE])])
            return types.messages.DialogFilters(filters=[folder(7, include=[BOB])])

    async def scenario():
        client = SlowFirstClient()
        first = asyncio.create_task(folder_allowlist.refresh("default", client))
        await asyncio.sleep(0)
        await folder_allowlist.refresh("default", client)
        client.release_first.set()
        await first

    asyncio.run(scenario())
    assert folder_allowlist.allowed_chat_ids("default") == {222}


def test_each_account_sees_only_its_own_folders(monkeypatch):
    load("work", [folder(7, include=[ALICE])], monkeypatch)
    load("home", [folder(7, include=[BOB])], monkeypatch)

    token = as_account("work")
    try:
        assert is_chat_allowed(111)
        assert not is_chat_allowed(222)
    finally:
        runtime._CURRENT_ACCOUNT.reset(token)

    token = as_account("home")
    try:
        assert is_chat_allowed(222)
        assert not is_chat_allowed(111)
    finally:
        runtime._CURRENT_ACCOUNT.reset(token)

    # Outside any account (e.g. a single-account server) every loaded account applies.
    assert folder_allowlist.allowed_chat_ids(None) == {111, 222}


def _dialog_filter_reads(client):
    return sum(
        isinstance(request, functions.messages.GetDialogFiltersRequest)
        for request in client.requests
    )


def test_rapid_folder_updates_share_one_read_and_one_follow_up(monkeypatch):
    client = load("default", [folder(7, include=[ALICE])], monkeypatch)
    started = _dialog_filter_reads(client)
    client.filters = [folder(7, include=[BOB])]
    callback, _event = client.handlers[0]
    updates = [types.UpdateDialogFilter(id=7) for _ in range(20)]
    updates += [types.UpdateDialogFilters() for _ in range(5)]

    async def burst():
        await asyncio.gather(*(callback(update) for update in updates))

    asyncio.run(burst())

    # One in-flight messages.getDialogFilters plus at most one queued follow-up.
    assert _dialog_filter_reads(client) - started in (1, 2)
    assert folder_allowlist.allowed_chat_ids("default") == {222}


def test_refreshes_for_one_account_wait_out_the_minimum_interval(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "7")
    monkeypatch.setattr(folder_allowlist, "_REFRESH_MIN_INTERVAL", 5.0)
    slept = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        # Zero yields are the fake RPC giving other tasks a turn, not spacing.
        if delay > 0:
            slept.append(delay)
            return
        await real_sleep(delay)

    monkeypatch.setattr(folder_allowlist.asyncio, "sleep", fake_sleep)
    default = FakeClient([folder(7, include=[ALICE])])
    home = FakeClient([folder(7, include=[BOB])])

    async def scenario():
        await folder_allowlist.refresh("default", default)
        default.filters = [folder(7, include=[BOB])]
        await folder_allowlist.refresh("home", home)
        await folder_allowlist.refresh("default", default)

    asyncio.run(scenario())

    assert len(slept) == 1
    assert slept[0] == pytest.approx(5.0, abs=0.05)
    assert _dialog_filter_reads(default) == 2
    assert _dialog_filter_reads(home) == 1
    assert folder_allowlist.allowed_chat_ids("default") == {222}
    assert folder_allowlist.allowed_chat_ids("home") == {222}


def test_flood_wait_is_reported_and_fails_closed(monkeypatch, caplog):
    from telethon.errors import FloodWaitError

    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "7")
    monkeypatch.setenv("TELEGRAM_FLOODGATE", "1")
    client = FakeClient(
        [folder(7, include=[ALICE])], error=FloodWaitError(request=None, capture=90)
    )

    async def scenario():
        await folder_allowlist.install("default", client)
        # The flood pushed the next read out. A new request must not hit Telegram yet.
        again = asyncio.create_task(folder_allowlist.refresh("default", client))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        still_waiting = len(client.requests)
        again.cancel()
        await asyncio.gather(again, return_exceptions=True)
        return still_waiting

    with caplog.at_level(logging.WARNING, logger="telegram_mcp"):
        still_waiting = asyncio.run(scenario())

    assert still_waiting == 1
    assert _dialog_filter_reads(client) == 1
    assert folder_allowlist.allowed_chat_ids("default") == frozenset()
    assert not is_chat_allowed(111)
    assert "Could not read Telegram folders" in caplog.text
    assert "caused by NoneType" not in caplog.text
    gate, breaker = runtime._floodgate()
    assert gate.snapshot("default")["flood_events_in_window"] == 1
    assert breaker.cooldown_remaining(folder_allowlist._REFRESH_OPERATION, "default") is not None
