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
