"""MCP-only folder planning and reversible private-folder updates (synthetic data)."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, functions, types
from telethon._updates import EntityCache
from telethon.errors import BadRequestError

from telegram_mcp import runtime
from telegram_mcp.floodgate import RateLimitSpec, TelegramRateLimitGate
from telegram_mcp.tools import folders


def private_folder(**overrides):
    values = dict(
        id=2,
        title=types.TextWithEntities("Original", []),
        emoticon="📁",
        color=3,
        pinned_peers=[types.InputPeerUser(1, 101)],
        include_peers=[types.InputPeerUser(2, 202)],
        exclude_peers=[types.InputPeerChannel(3, 303)],
        contacts=True,
        non_contacts=False,
        groups=True,
        broadcasts=False,
        bots=True,
        exclude_muted=True,
        exclude_read=True,
        exclude_archived=True,
        title_noanimate=True,
    )
    values.update(overrides)
    return types.DialogFilter(**values)


def config(chats=3, pinned=2):
    return types.help.AppConfig(
        hash=1,
        config=types.JsonObject(
            [
                types.JsonObjectValue(key, types.JsonNumber(value))
                for key, value in {
                    "dialog_filters_limit_default": 7,
                    "dialog_filters_limit_premium": 23,
                    "dialog_filters_chats_limit_default": chats,
                    "dialog_filters_chats_limit_premium": chats + 2,
                    "dialogs_folder_pinned_limit_default": pinned,
                    "dialogs_folder_pinned_limit_premium": pinned + 2,
                }.items()
            ]
        ),
    )


class Client:
    _self_id = None

    def __init__(self, definition=None, premium=False, app_config=None):
        self.filters = [types.DialogFilterDefault(), definition or private_folder()]
        self.premium = premium
        self.config = config() if app_config is None else app_config
        self.requests = []
        self.reject = False
        self.on_resolve = None

    async def get_me(self, input_peer=False):
        if isinstance(self.premium, BaseException):
            raise self.premium
        if input_peer:
            return types.InputPeerUser(99, 999)
        return SimpleNamespace(id=99, premium=self.premium)

    async def get_input_entity(self, identifier):
        if self.on_resolve:
            self.on_resolve()
        return types.InputPeerUser(identifier, 999)

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.messages.GetDialogFiltersRequest):
            return SimpleNamespace(filters=copy.deepcopy(self.filters), tags_enabled=True)
        if isinstance(request, functions.help.GetAppConfigRequest):
            if isinstance(self.config, BaseException):
                raise self.config
            return self.config
        if isinstance(request, functions.messages.UpdateDialogFilterRequest):
            assert request.filter is not None, "Folder deletion is forbidden"
            if self.reject:
                raise BadRequestError(request, "FILTER_INCLUDE_EMPTY")
            self.filters[1] = copy.deepcopy(request.filter)
            return True
        pytest.fail("Unexpected RPC: " + type(request).__name__)

    @property
    def updates(self):
        return [
            r for r in self.requests if isinstance(r, functions.messages.UpdateDialogFilterRequest)
        ]


class IdentityClient(Client):
    """Looks up the account the way Telethon does: a request until the ID is known."""

    get_me = TelegramClient.get_me
    _self_id = TelegramClient._self_id

    def __init__(self, definition):
        super().__init__(definition)
        self._mb_entity_cache = EntityCache()

    async def __call__(self, request):
        if isinstance(request, functions.users.GetUsersRequest):
            self.requests.append(request)
            return [types.User(id=99, is_self=True, access_hash=999)]
        return await super().__call__(request)

    @property
    def identity_lookups(self):
        return [r for r in self.requests if isinstance(r, functions.users.GetUsersRequest)]


@pytest.fixture
def request_budget(monkeypatch):
    """Give the floodgate a default budget of the given number of requests."""
    monkeypatch.delenv("TELEGRAM_FLOODGATE", raising=False)

    def install(max_calls):
        gate = TelegramRateLimitGate(
            category_limits={"default": RateLimitSpec(max_calls, 60.0, jitter_sec=0.0)}
        )
        monkeypatch.setattr(runtime, "_floodgate_gate", gate)
        monkeypatch.setattr(runtime, "_floodgate_breaker", runtime.FloodCircuitBreaker())

    return install


@pytest.fixture
def client(monkeypatch):
    cl = Client()
    monkeypatch.setattr(folders, "get_client", lambda account=None: cl)

    async def connected(*args):
        pass

    async def resolve(identifier, cl):
        return await cl.get_input_entity(identifier)

    monkeypatch.setattr(folders, "ensure_connected", connected)
    monkeypatch.setattr(folders, "resolve_input_entity", resolve)
    return cl


def parsed(result):
    return json.loads(result)


@pytest.mark.asyncio
async def test_private_folder_display_flags_match_and_preserve_values(client):
    client.filters[1] = private_folder(
        contacts=True,
        non_contacts=False,
        groups=None,
        pinned_peers=[],
        include_peers=[],
        exclude_peers=[],
    )
    expected = {
        "contacts": True,
        "non_contacts": False,
        "groups": None,
        "broadcasts": False,
        "bots": True,
        "exclude_muted": True,
        "exclude_read": True,
        "exclude_archived": True,
    }
    listing = parsed(await folders.list_folders())["folders"][0]
    detail = parsed(await folders.get_folder(2))
    assert {name: listing[name] for name in expected} == expected
    assert detail["filters"] == expected


def test_folder_rule_flags_default_only_missing_values():
    flags = folders._folder_rule_flags(SimpleNamespace(contacts=None, groups=True))
    assert flags["contacts"] is None
    assert flags["groups"] is True
    assert flags["bots"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_folder_titles_preserve_raw_snapshot_and_sanitize_display(client, shared, wrapped):
    title = "Work\nChat"
    title_value = types.TextWithEntities(title, []) if wrapped else title
    if shared:
        definition = types.DialogFilterChatlist(2, title_value, [], [])
    else:
        definition = private_folder(
            title=title_value, pinned_peers=[], include_peers=[], exclude_peers=[]
        )
    client.filters[1] = definition

    snapshot = parsed(await folders.get_folder_snapshot())
    listing = parsed(await folders.list_folders())
    detail = parsed(await folders.get_folder(2))

    assert snapshot["folders"][1]["definition"]["title"] == title
    assert listing["folders"][0]["title"] == "Work Chat"
    assert detail["title"] == "Work Chat"


@pytest.mark.asyncio
async def test_list_folders_keeps_private_and_shared_fields_and_counts(client):
    private = private_folder(
        title="Work\nChat",
        include_peers=[types.InputPeerUser(1, 101), types.InputPeerUser(2, 202)],
        pinned_peers=[],
    )
    shared = types.DialogFilterChatlist(
        id=3,
        title=types.TextWithEntities("Shared\nChat", []),
        include_peers=[types.InputPeerUser(1, 101)],
        pinned_peers=[types.InputPeerUser(1, 101)],
    )
    client.filters = [types.DialogFilterDefault(), shared, private]

    result = parsed(await folders.list_folders())

    assert result == {
        "folders": [
            {
                "id": 3,
                "title": "Shared Chat",
                "emoticon": None,
                "type": "shared",
                "included_peers_count": 1,
                "pinned_peers_count": 1,
            },
            {
                "id": 2,
                "title": "Work Chat",
                "emoticon": "📁",
                "contacts": True,
                "non_contacts": False,
                "groups": True,
                "broadcasts": False,
                "bots": True,
                "exclude_muted": True,
                "exclude_read": True,
                "exclude_archived": True,
                "included_peers_count": 2,
                "excluded_peers_count": 1,
                "pinned_peers_count": 0,
            },
        ],
        "count": 2,
    }
    assert client.requests == [functions.messages.GetDialogFiltersRequest()]


@pytest.mark.asyncio
async def test_list_folders_with_only_system_filter_reports_empty(client):
    client.filters = [types.DialogFilterDefault()]

    assert await folders.list_folders() == "No folders found. Create one with create_folder tool."
    assert client.requests == [functions.messages.GetDialogFiltersRequest()]


def test_find_folder_accepts_private_and_shared_filters_in_order():
    private = private_folder()
    shared = types.DialogFilterChatlist(2, types.TextWithEntities("Shared", []), [], [])
    other = private_folder(id=3)
    filters = [types.DialogFilterDefault(), other, shared, private]

    assert folders._find_folder(filters, 2) is shared
    assert folders._find_folder(filters, 3) is other
    assert folders._find_folder(filters, 0) is None
    assert folders._find_folder(filters, 99) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "folder_ids, expected, writes_order",
    [
        ([3, 2, 3], "Folders reordered: [3, 2, 3]", True),
        ([3], "All folder IDs must be included. Missing: {2}", False),
        ([3, 0, 2], "Folder ID 0 not found. Use list_folders to see available folders.", False),
        ([3, 9, 0], "Folder ID 9 not found. Use list_folders to see available folders.", False),
    ],
)
async def test_reorder_folders_uses_private_and_shared_filters(
    monkeypatch, folder_ids, expected, writes_order
):
    filters = [
        types.DialogFilterDefault(),
        private_folder(),
        types.DialogFilterChatlist(3, types.TextWithEntities("Shared", []), [], []),
    ]
    cl = AsyncMock(return_value=SimpleNamespace(filters=filters))
    monkeypatch.setattr(folders, "get_client", lambda account=None: cl)
    monkeypatch.setattr(folders, "ensure_connected", AsyncMock())

    _, response = await folders.mcp.call_tool("reorder_folders", {"folder_ids": folder_ids})
    assert response["result"] == expected
    requests = [functions.messages.GetDialogFiltersRequest()]
    if writes_order:
        requests.append(functions.messages.UpdateDialogFiltersOrderRequest(order=folder_ids))
    assert [call.args[0] for call in cl.await_args_list] == requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "folder",
    [
        private_folder(title="Work\nChat"),
        types.DialogFilterChatlist(2, types.TextWithEntities("Work\nChat", []), [], []),
    ],
    ids=["private", "shared"],
)
async def test_delete_folder_removes_only_the_matching_filter(monkeypatch, folder):
    cl = AsyncMock(return_value=SimpleNamespace(filters=[types.DialogFilterDefault(), folder]))
    monkeypatch.setattr(folders, "get_client", lambda account=None: cl)
    monkeypatch.setattr(folders, "ensure_connected", AsyncMock())

    assert (
        await folders.delete_folder(2) == "Folder 'Work Chat' (ID 2) deleted. Chats are preserved."
    )
    assert [call.args[0] for call in cl.await_args_list] == [
        functions.messages.GetDialogFiltersRequest(),
        functions.messages.UpdateDialogFilterRequest(id=2, filter=None),
    ]


@pytest.mark.asyncio
async def test_delete_folder_rejects_system_and_missing_folders(client):
    assert await folders.delete_folder(1) == (
        "Cannot delete system folder (ID 1). Only custom folders can be deleted."
    )
    assert client.requests == []

    assert (
        await folders.delete_folder(99) == "Folder with ID 99 not found (may already be deleted)."
    )
    assert client.requests == [functions.messages.GetDialogFiltersRequest()]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", ["get_folder", "add_chat_to_folder", "remove_chat_from_folder"]
)
async def test_folder_operations_report_missing_folder(client, operation):
    kwargs = {"folder_id": 99}
    if operation != "get_folder":
        kwargs["chat_id"] = 123
    assert await getattr(folders, operation)(**kwargs) == (
        "Folder with ID 99 not found. Use list_folders to see available folders."
    )
    assert not client.updates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chat_id, removed_from",
    [(2, "include_peers"), (1, "pinned_peers"), (3, None)],
    ids=["included-only", "pinned-only", "absent"],
)
async def test_remove_chat_from_folder_writes_only_when_membership_changes(
    client, chat_id, removed_from
):
    _, response = await folders.mcp.call_tool(
        "remove_chat_from_folder", {"folder_id": 2, "chat_id": chat_id}
    )

    read = functions.messages.GetDialogFiltersRequest()
    if removed_from is None:
        assert response["result"] == "Chat 3 was not in folder 2."
        assert client.requests == [read]
    else:
        assert response["result"] == f"Chat {chat_id} removed from folder 2."
        expected = private_folder(**{removed_from: []})
        assert client.requests == [
            read,
            functions.messages.UpdateDialogFilterRequest(id=2, filter=expected),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("other_ids", [[], [5, 6, 7, 8, 8]])
async def test_create_folder_uses_first_free_id_and_counts_all_custom_entries(client, other_ids):
    client.filters.append(
        types.DialogFilterChatlist(
            id=4,
            title=types.TextWithEntities("Shared", []),
            pinned_peers=[],
            include_peers=[],
        )
    )
    client.filters.extend(private_folder(id=folder_id) for folder_id in other_ids)

    result = await folders.create_folder("New")

    reads = [
        functions.messages.GetDialogFiltersRequest,
        functions.help.GetAppConfigRequest,
    ]
    if other_ids:
        assert result == (
            "Cannot create folder: you've reached Telegram's folder limit "
            "of 7 for your regular account (7 folders). Delete a folder first."
        )
        assert [type(request) for request in client.requests] == reads
    else:
        assert parsed(result)["folder_id"] == 3
        assert [type(request) for request in client.requests] == [
            *reads,
            functions.messages.UpdateDialogFilterRequest,
        ]
        assert client.updates[0].id == client.updates[0].filter.id == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "premium,tier,folder_limit,chat_limit,pin_limit",
    [(False, "default", 7, 3, 2), (True, "premium", 23, 5, 4)],
)
async def test_limits_exposes_effective_tier(
    client, premium, tier, folder_limit, chat_limit, pin_limit
):
    client.premium = premium
    result = parsed(await folders.get_folder_limits())
    assert result["premium"] is premium
    assert result["limits"] == {
        "folders": folder_limit,
        "chats_per_folder": chat_limit,
        "pinned_per_folder": pin_limit,
    }
    assert result["config_keys"] == {
        "folders": f"dialog_filters_limit_{tier}",
        "chats_per_folder": f"dialog_filters_chats_limit_{tier}",
        "pinned_per_folder": f"dialogs_folder_pinned_limit_{tier}",
    }
    assert result["title_limit_utf16"] == 12
    assert not client.updates


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["account", "config", "not_modified", "missing"])
async def test_limits_reports_unknown_without_invented_defaults(client, failure):
    if failure == "account":
        client.premium = RuntimeError("unavailable")
    elif failure == "config":
        client.config = RuntimeError("unavailable")
    elif failure == "not_modified":
        client.config = types.help.AppConfigNotModified()
    else:
        client.config = types.help.AppConfig(1, types.JsonObject([]))
    result = parsed(await folders.get_folder_limits())
    default_keys = {
        "folders": "dialog_filters_limit_default",
        "chats_per_folder": "dialog_filters_chats_limit_default",
        "pinned_per_folder": "dialogs_folder_pinned_limit_default",
    }
    assert result["limits"] == dict.fromkeys(default_keys)
    assert result["config_keys"] == (
        dict.fromkeys(default_keys) if failure == "account" else default_keys
    )
    assert result["config_available"] is (failure in {"account", "missing"})
    assert not client.updates


@pytest.mark.asyncio
async def test_snapshot_contains_complete_definitions_and_order_without_access_hashes(client):
    client.filters[1].title = types.TextWithEntities(
        "🙂", [types.MessageEntityCustomEmoji(0, 2, 123)]
    )
    client.filters.append(
        types.DialogFilterChatlist(
            5,
            types.TextWithEntities("Shared", []),
            [],
            [],
            has_my_invites=True,
            color=4,
            title_noanimate=True,
        )
    )
    result = parsed(await folders.get_folder_snapshot())
    assert result["folder_order"] == [0, 2, 5]
    assert result["tags_enabled"] is True
    private = result["folders"][1]
    patch = private["definition"]
    assert patch["title"] == "🙂"
    assert patch["title_entities"][0]["document_id"] == 123
    assert patch["color"] == 3 and patch["title_noanimate"] is True
    assert patch["pinned_chat_ids"] == [1] and patch["exclude_chat_ids"] == [-1000000000003]
    assert all(flag in patch for flag in folders._FOLDER_FLAGS)
    shared = result["folders"][2]
    assert shared["has_my_invites"] is True
    assert shared["definition"] == {
        "title": "Shared",
        "title_entities": [],
        "emoticon": None,
        "color": 4,
        "title_noanimate": True,
        "include_chat_ids": [],
        "pinned_chat_ids": [],
    }
    assert "access_hash" not in json.dumps(result)
    assert not client.updates


@pytest.mark.asyncio
async def test_snapshot_resolves_self_to_stable_id(client):
    client.filters[1].include_peers = [types.InputPeerSelf()]
    result = parsed(await folders.get_folder_snapshot())
    assert result["folders"][1]["definition"]["include_chat_ids"] == [99]


@pytest.mark.asyncio
async def test_partial_patch_preserves_unspecified_fields_and_target_id(client):
    client.filters[1].title.entities = [types.MessageEntityBold(offset=0, length=8)]
    before = client.filters[1].to_dict()
    result = parsed(await folders.update_folder(2, {"title": "New"}))
    assert [type(request) for request in client.requests] == [
        functions.messages.GetDialogFiltersRequest,
        functions.help.GetAppConfigRequest,
        functions.messages.GetDialogFiltersRequest,
        functions.messages.UpdateDialogFilterRequest,
    ]
    snapshot = parsed(await folders.get_folder_snapshot())["folders"][1]
    assert result == {
        "success": True,
        "folder_id": 2,
        "changed": True,
        "revision": snapshot["revision"],
    }
    after = client.updates[0].filter.to_dict()
    before["title"] = types.TextWithEntities("New", []).to_dict()
    assert after == before
    assert client.updates[0].id == 2


@pytest.mark.asyncio
async def test_title_entities_patch_uses_existing_title_text(client):
    client.filters[1].title = types.TextWithEntities(
        "🙂", [types.MessageEntityBold(offset=0, length=2)]
    )
    entity = types.MessageEntityCustomEmoji(offset=0, length=2, document_id=123)

    result = parsed(await folders.update_folder(2, {"title_entities": [entity.to_dict()]}))

    assert result["changed"] is True
    assert client.updates[0].filter.title == types.TextWithEntities("🙂", [entity])


@pytest.mark.asyncio
async def test_membership_patch_preserves_pins_excludes_flags(client):
    original = copy.deepcopy(client.filters[1])
    await folders.update_folder(2, {"include_chat_ids": [7, 8]})
    actual = client.updates[0].filter
    assert [p.user_id for p in actual.include_peers] == [7, 8]
    assert actual.pinned_peers == original.pinned_peers
    assert actual.exclude_peers == original.exclude_peers
    assert actual.exclude_archived is True


@pytest.mark.asyncio
async def test_membership_patch_reuses_peers_across_lists(client, monkeypatch):
    new_peer = types.InputPeerUser(7, 707)
    resolve = AsyncMock(return_value=new_peer)
    monkeypatch.setattr(folders, "resolve_input_entity", resolve)

    result = parsed(
        await folders.update_folder(
            2, {"include_chat_ids": [2, 1], "pinned_chat_ids": [2, 1], "exclude_chat_ids": [7]}
        )
    )

    assert result["changed"] is True
    resolve.assert_awaited_once_with(7, client)
    sent = client.updates[0].filter
    expected = [types.InputPeerUser(2, 202), types.InputPeerUser(1, 101)]
    assert sent.include_peers == sent.pinned_peers == expected
    assert sent.exclude_peers == [new_peer]
    assert [type(request) for request in client.requests] == [
        functions.messages.GetDialogFiltersRequest,
        functions.help.GetAppConfigRequest,
        functions.messages.GetDialogFiltersRequest,
        functions.messages.UpdateDialogFilterRequest,
    ]


@pytest.mark.asyncio
async def test_archived_inclusion_only_changes_filter_rule(client):
    result = parsed(await folders.update_folder(2, {"exclude_archived": False}))
    assert result["success"] is True
    assert client.updates[0].filter.exclude_archived is False
    assert all(
        isinstance(
            r,
            (
                functions.messages.GetDialogFiltersRequest,
                functions.help.GetAppConfigRequest,
                functions.messages.UpdateDialogFilterRequest,
            ),
        )
        for r in client.requests
    )


@pytest.mark.asyncio
async def test_snapshot_definition_restores_private_folder_state(client):
    original = client.filters[1].to_dict()
    snapshot = parsed(await folders.get_folder_snapshot())["folders"][1]
    await folders.update_folder(
        2,
        {
            "title": "Changed",
            "include_chat_ids": [9],
            "exclude_archived": False,
            "emoticon": None,
            "color": None,
            "title_noanimate": False,
        },
    )
    result = parsed(await folders.update_folder(2, snapshot["definition"]))
    assert result["success"] is True
    restored = client.updates[-1].filter.to_dict()
    # Access hashes may be refreshed by resolution; compare stable peer IDs/state.
    for key in ("include_peers", "pinned_peers", "exclude_peers"):
        for peer in restored[key]:
            peer.pop("access_hash", None)
        for peer in original[key]:
            peer.pop("access_hash", None)
    assert restored == original


@pytest.mark.asyncio
@pytest.mark.parametrize("id_value", [0, 1, -1, True, 2**31, "2"])
async def test_invalid_folder_ids_never_write(client, id_value):
    assert "Error" in await folders.update_folder(id_value, {"title": "New"})
    assert not client.requests


@pytest.mark.asyncio
async def test_missing_and_shared_folders_refused(client):
    assert "not found" in await folders.update_folder(9, {"title": "New"})
    client.filters[1] = types.DialogFilterChatlist(2, types.TextWithEntities("Shared", []), [], [])
    assert "shared" in (await folders.update_folder(2, {"title": "New"})).lower()
    assert not client.updates


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["", " " * 3, "x" * 13, "😀" * 7])
async def test_title_validation_before_rpc(client, title):
    assert (
        await folders.update_folder(2, {"title": title})
        == "Error: title must be nonempty and at most 12 UTF-16 units."
    )
    assert not client.requests


@pytest.mark.asyncio
async def test_title_utf16_boundary(client):
    title = "😀" * 6
    entity = types.MessageEntityBold(offset=10, length=2)
    _, response = await folders.mcp.call_tool(
        "update_folder",
        {
            "folder_id": 2,
            "patch": {"title": title, "title_entities": [entity.to_dict()]},
        },
    )

    assert parsed(response["result"])["success"] is True
    assert client.updates[0].filter.title == types.TextWithEntities(title, [entity])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patch",
    [
        {"unknown": True},
        {"include_chat_ids": [0]},
        {"include_chat_ids": [True]},
        {"include_chat_ids": [2**63]},
        {"include_chat_ids": [1, 1]},
        {"color": 8},
        {"exclude_archived": "false"},
        {"title_entities": [{"_": "GetDialogFiltersRequest"}]},
        {
            "title_entities": [
                {"_": "MessageEntityCustomEmoji", "offset": 0, "length": 2, "document_id": "x"}
            ]
        },
    ],
)
async def test_invalid_patch_never_writes(client, patch):
    assert "Error" in await folders.update_folder(2, patch)
    assert not client.updates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer_ids, expected",
    [
        ([9], "Error: title_entities must be a list."),
        ([0], "Error: peer lists require unique, nonzero marked integer chat IDs."),
    ],
)
async def test_title_entity_list_validation_follows_other_patch_fields(client, peer_ids, expected):
    patch = {"title_entities": None, "include_chat_ids": peer_ids}
    assert await folders.update_folder(2, patch) == expected
    assert not client.requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "premium,count,allowed",
    [(False, 2, True), (False, 3, False), (True, 4, True), (True, 5, False)],
)
async def test_explicit_peer_limit_counts_pinned_union(client, premium, count, allowed):
    client.premium = premium
    result = await folders.update_folder(2, {"include_chat_ids": list(range(10, 10 + count))})
    assert bool(client.updates) is allowed
    if not allowed:
        assert "limit" in result


@pytest.mark.asyncio
async def test_pinned_overlap_not_double_counted_and_exclusions_limited_separately(client):
    assert parsed(await folders.update_folder(2, {"include_chat_ids": [1, 2, 3]}))["success"]
    client.requests.clear()
    assert "limit" in await folders.update_folder(2, {"exclude_chat_ids": [4, 5, 6, 7]})
    assert not client.updates


@pytest.mark.asyncio
async def test_config_failure_retains_server_validation(client):
    client.config = RuntimeError("unavailable")
    assert parsed(await folders.update_folder(2, {"include_chat_ids": list(range(10, 20))}))[
        "success"
    ]
    client.reject = True
    assert "success" not in await folders.update_folder(2, {"title": "Failed"})


@pytest.mark.asyncio
async def test_expected_revision_refuses_stale_plan(client):
    before = parsed(await folders.get_folder_snapshot())["folders"][1]
    client.filters[1].title = types.TextWithEntities("External", [])
    assert "changed" in await folders.update_folder(
        2, {"title": "New"}, expected_revision=before["revision"]
    )
    assert not client.updates


@pytest.mark.asyncio
async def test_refetch_detects_changes_during_resolution(client):
    client.on_resolve = lambda: setattr(client.filters[1], "exclude_archived", False)
    result = await folders.update_folder(2, {"include_chat_ids": [9]})
    assert (
        result == "Error: folder changed while preparing the update; read a fresh snapshot first."
    )
    assert [type(request) for request in client.requests] == [
        functions.messages.GetDialogFiltersRequest,
        functions.help.GetAppConfigRequest,
        functions.messages.GetDialogFiltersRequest,
    ]


@pytest.mark.asyncio
async def test_cancellation_propagates(client):
    client.config = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await folders.get_folder_limits()


@pytest.mark.asyncio
async def test_tools_registered_with_correct_readonly_annotations():
    tools = {t.name: t for t in await folders.mcp.list_tools()}
    assert tools["get_folder_limits"].annotations.readOnlyHint is True
    assert tools["get_folder_snapshot"].annotations.readOnlyHint is True
    assert tools["update_folder"].annotations.readOnlyHint is not True
    assert tools["update_folder"].annotations.idempotentHint is True
    assert "patch" in tools["update_folder"].inputSchema["properties"]


@pytest.mark.asyncio
async def test_noop_patch_does_not_write(client):
    snapshot = parsed(await folders.get_folder_snapshot())["folders"][1]
    client.requests.clear()
    result = parsed(await folders.update_folder(2, snapshot["definition"], snapshot["revision"]))
    assert result == {
        "success": True,
        "folder_id": 2,
        "changed": False,
        "revision": snapshot["revision"],
    }
    assert [type(request) for request in client.requests] == [
        functions.messages.GetDialogFiltersRequest,
        functions.help.GetAppConfigRequest,
    ]


@pytest.mark.asyncio
async def test_snapshot_is_complete_or_errors_on_unknown_self_identity(client):
    client.filters[1].include_peers = [types.InputPeerSelf()]
    client.premium = RuntimeError("unavailable")
    result = await folders.get_folder_snapshot()
    assert "schema_version" not in result
    assert not client.updates


@pytest.mark.asyncio
async def test_allowlist_does_not_leak_complete_snapshot_or_update(client, monkeypatch):
    monkeypatch.setattr(folders, "is_chat_allowlist_enabled", lambda: True)
    assert "allowlist" in await folders.get_folder_snapshot()
    assert "allowlist" in await folders.update_folder(2, {"title": "New"})
    assert not client.requests


@pytest.mark.asyncio
async def test_pinned_count_limit_and_include_exclude_overlap(client):
    assert "limit" in await folders.update_folder(2, {"pinned_chat_ids": [1, 4, 5]})
    assert "overlap" in await folders.update_folder(2, {"exclude_chat_ids": [1]})
    assert not client.updates


@pytest.mark.asyncio
async def test_overlap_reported_before_peer_limit(client):
    result = await folders.update_folder(2, {"exclude_chat_ids": [1, 4, 5, 6]})
    assert result == "Error: included/pinned and excluded peer lists must not overlap."
    assert [type(r) for r in client.requests] == [
        functions.messages.GetDialogFiltersRequest,
        functions.help.GetAppConfigRequest,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule", [None, "contacts", "non_contacts", "groups", "broadcasts", "bots"]
)
async def test_update_without_explicit_peers_requires_an_inclusion_rule(client, rule):
    patch = {flag: False for flag in ("contacts", "non_contacts", "groups", "broadcasts", "bots")}
    patch.update(include_chat_ids=[], pinned_chat_ids=[])
    if rule is not None:
        patch[rule] = True

    result = await folders.update_folder(2, patch)
    if rule is None:
        assert result == "Error: folder needs at least one included peer or inclusion rule."
        assert [type(r) for r in client.requests] == [functions.messages.GetDialogFiltersRequest]
        return

    assert parsed(result)["changed"] is True
    assert [type(r) for r in client.requests] == [
        functions.messages.GetDialogFiltersRequest,
        functions.help.GetAppConfigRequest,
        functions.messages.GetDialogFiltersRequest,
        functions.messages.UpdateDialogFilterRequest,
    ]
    assert getattr(client.updates[0].filter, rule) is True


@pytest.mark.asyncio
async def test_invalid_title_entity_bounds(client, monkeypatch):
    resolve = AsyncMock()
    monkeypatch.setattr(folders, "resolve_input_entity", resolve)
    result = await folders.update_folder(
        2,
        {
            "title": "🙂",
            "title_entities": [
                {"_": "MessageEntityCustomEmoji", "offset": 1, "length": 2, "document_id": 123}
            ],
            "include_chat_ids": [9],
        },
    )
    assert result == "Error: title entity is outside the UTF-16 text range."
    assert client.requests == [functions.messages.GetDialogFiltersRequest()]
    resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_restore_title_entities_and_clear_display_options(client):
    original = client.filters[1].to_dict()
    patch = {
        "title": "🙂",
        "title_entities": [
            {"_": "MessageEntityCustomEmoji", "offset": 0, "length": 2, "document_id": 123}
        ],
        "emoticon": None,
        "color": None,
        "title_noanimate": False,
    }
    result = parsed(await folders.update_folder(2, patch))
    assert result["success"]
    actual = client.updates[0].filter
    assert actual.title.entities[0].document_id == 123
    assert actual.color is None and actual.emoticon is None
    assert actual.title_noanimate is False
    assert actual.include_peers[0].to_dict() == original["include_peers"][0]


@pytest.mark.asyncio
async def test_membership_resolution_refuses_wrong_peer_identity(client, monkeypatch):
    async def wrong(*args):
        return types.InputPeerChat(9)

    monkeypatch.setattr(folders, "resolve_input_entity", wrong)
    assert "identity" in await folders.update_folder(2, {"include_chat_ids": [9]})
    assert not client.updates


@pytest.mark.asyncio
async def test_expected_revision_ignores_include_order_but_preserves_pin_order(client):
    client.filters[1].include_peers = [types.InputPeerUser(2, 202), types.InputPeerUser(4, 404)]
    original = parsed(await folders.get_folder_snapshot())["folders"][1]["revision"]
    client.filters[1].include_peers.reverse()
    assert parsed(await folders.update_folder(2, {"title": "New"}, original))["success"]
    client.filters[1].pinned_peers = [types.InputPeerUser(1, 101), types.InputPeerUser(5, 505)]
    original = parsed(await folders.get_folder_snapshot())["folders"][1]["revision"]
    client.filters[1].pinned_peers.reverse()
    assert "changed" in await folders.update_folder(2, {"title": "Newest"}, original)


@pytest.mark.asyncio
async def test_multi_account_reads_and_writes_route_selected_client(client, monkeypatch):
    second = Client(premium=True)
    monkeypatch.setattr(
        folders, "get_client", lambda account=None: second if account == "second" else client
    )
    assert parsed(await folders.get_folder_limits(account="second"))["premium"] is True
    assert parsed(await folders.update_folder(2, {"title": "Second"}, account="second"))["success"]
    assert not client.updates and len(second.updates) == 1


@pytest.mark.asyncio
async def test_saved_messages_can_be_added_by_stable_account_id(client, monkeypatch):
    async def saved_messages(*args):
        return types.InputPeerSelf()

    monkeypatch.setattr(folders, "resolve_input_entity", saved_messages)
    result = parsed(await folders.update_folder(2, {"include_chat_ids": [99]}))
    assert result["success"] is True
    assert isinstance(client.updates[0].filter.include_peers[0], types.InputPeerSelf)
    snapshot = parsed(await folders.get_folder_snapshot())
    assert snapshot["folders"][1]["definition"]["include_chat_ids"] == [99]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["include_peers", "pinned_peers"])
@pytest.mark.parametrize("action", ["add", "remove"])
async def test_chats_can_be_changed_in_a_folder_with_saved_messages(client, field, action):
    client.filters[1] = private_folder(
        include_peers=[types.InputPeerUser(2, 202)], pinned_peers=[]
    )
    getattr(client.filters[1], field).append(types.InputPeerSelf())

    if action == "add":
        result = await folders.add_chat_to_folder(folder_id=2, chat_id=3)
        assert result == "Chat 3 added to folder 2."
        expected = [types.InputPeerUser(2, 202), types.InputPeerUser(3, 999)]
    else:
        result = await folders.remove_chat_from_folder(folder_id=2, chat_id=2)
        assert result == "Chat 2 removed from folder 2."
        expected = []

    updated = client.updates[0].filter
    kept = getattr(updated, field)
    assert types.InputPeerSelf() in kept
    others = [
        peer
        for peer in updated.include_peers + updated.pinned_peers
        if peer != types.InputPeerSelf()
    ]
    assert others == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer", [types.InputPeerSelf(), types.InputPeerUser(99, 999)], ids=["self", "own-id"]
)
async def test_saved_messages_can_be_added_and_removed_once(client, monkeypatch, peer):
    async def saved_messages(*args):
        return peer

    monkeypatch.setattr(folders, "resolve_input_entity", saved_messages)

    assert await folders.add_chat_to_folder(2, "me") == "Chat me added to folder 2."
    assert client.filters[1].include_peers == [types.InputPeerUser(2, 202), peer]

    # Whichever form was sent, the folder can hold the account's own chat as InputPeerSelf.
    client.filters[1].include_peers[1] = types.InputPeerSelf()
    assert await folders.add_chat_to_folder(2, "me") == "Chat me is already in folder 2."
    assert len(client.updates) == 1

    assert await folders.remove_chat_from_folder(2, "me") == "Chat me removed from folder 2."
    assert client.filters[1].include_peers == [types.InputPeerUser(2, 202)]
    assert await folders.remove_chat_from_folder(2, "me") == "Chat me was not in folder 2."
    assert len(client.updates) == 2


@pytest.fixture
def saved_messages_client(client, monkeypatch):
    cl = IdentityClient(private_folder(include_peers=[types.InputPeerSelf()]))
    monkeypatch.setattr(folders, "get_client", lambda account=None: cl)
    return cl


@pytest.mark.asyncio
async def test_repeated_changes_look_up_saved_messages_once(saved_messages_client, request_budget):
    request_budget(6)  # five calls plus one identity lookup

    assert await folders.add_chat_to_folder(2, 3) == "Chat 3 added to folder 2."
    assert await folders.add_chat_to_folder(2, 3) == "Chat 3 is already in folder 2."
    assert await folders.add_chat_to_folder(2, 4) == "Chat 4 added to folder 2."
    assert await folders.remove_chat_from_folder(2, 3) == "Chat 3 removed from folder 2."
    assert await folders.remove_chat_from_folder(2, 3) == "Chat 3 was not in folder 2."

    assert len(saved_messages_client.identity_lookups) == 1
    assert len(saved_messages_client.updates) == 3
    # All six slots are spent, so the next call is refused before any request.
    sent = len(saved_messages_client.requests)
    refused = await folders.add_chat_to_folder(2, 5)
    assert "Rate limit exceeded (FloodGate)" in refused
    assert len(saved_messages_client.requests) == sent


@pytest.mark.asyncio
async def test_a_known_account_id_spends_no_slot(saved_messages_client, request_budget):
    saved_messages_client._mb_entity_cache.set_self_user(99, False, 999)
    request_budget(2)

    assert await folders.add_chat_to_folder(2, 3) == "Chat 3 added to folder 2."
    assert await folders.remove_chat_from_folder(2, 3) == "Chat 3 removed from folder 2."
    assert saved_messages_client.identity_lookups == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool", [folders.add_chat_to_folder, folders.remove_chat_from_folder], ids=["add", "remove"]
)
async def test_identity_lookup_waits_for_the_budget(saved_messages_client, request_budget, tool):
    request_budget(1)  # spent by the call itself, none left for the lookup

    result = await tool(2, 3)

    assert "Rate limit exceeded (FloodGate)" in result
    assert saved_messages_client.identity_lookups == []
    assert saved_messages_client.updates == []


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("action", ["add", "remove"])
async def test_chat_updates_preserve_folder_metadata(client, shared, action):
    original = private_folder(
        groups=None,
        pinned_peers=[types.InputPeerUser(1, 101)],
        include_peers=[types.InputPeerUser(1, 101), types.InputPeerUser(2, 202)],
    )
    if shared:
        original = types.DialogFilterChatlist(
            id=original.id,
            title=original.title,
            emoticon=original.emoticon,
            color=original.color,
            title_noanimate=original.title_noanimate,
            pinned_peers=original.pinned_peers,
            include_peers=original.include_peers,
        )
    client.filters[1] = original
    before = original.to_dict()

    if action == "add":
        result = await folders.add_chat_to_folder(folder_id=2, chat_id=3, pinned=True)
        assert result == "Chat 3 added to folder 2 (pinned)."
        expected_included, expected_pinned = [1, 2, 3], [1, 3]
    else:
        result = await folders.remove_chat_from_folder(folder_id=2, chat_id=1)
        assert result == "Chat 1 removed from folder 2."
        expected_included, expected_pinned = [2], []

    assert len(client.updates) == 1
    updated = client.updates[0].filter
    assert type(updated) is type(original)
    assert [peer.user_id for peer in updated.include_peers] == expected_included
    assert [peer.user_id for peer in updated.pinned_peers] == expected_pinned
    after = updated.to_dict()
    for key in before.keys() - {"include_peers", "pinned_peers"}:
        assert after[key] == before[key]


@pytest.mark.asyncio
async def test_javascript_client_restores_a_custom_emoji_title(client, javascript_client):
    emoji = types.MessageEntityCustomEmoji(offset=0, length=2, document_id=5390871221226233431)
    client.filters[1].title = types.TextWithEntities("🙂", [emoji])

    definition = (await javascript_client("get_folder_snapshot"))["folders"][1]["definition"]
    await javascript_client("update_folder", folder_id=2, patch={**definition, "color": 1})

    assert client.updates[0].filter.title == types.TextWithEntities("🙂", [emoji])
    assert definition["title_entities"][0]["document_id"] == "5390871221226233431"
