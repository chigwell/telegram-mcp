"""Source failures and native migration metadata without private payloads."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import errors, types

from telegram_mcp import runtime
from telegram_mcp.tools import chats


@pytest.mark.parametrize(
    "error, reason",
    [
        (errors.ChannelPrivateError(request=None), "source_access_denied"),
        (errors.ChannelInvalidError(request=None), "invalid_peer"),
        (errors.AuthKeyUnregisteredError(request=None), "authentication_required"),
        (TimeoutError("private payload"), "transport_timeout"),
        (ConnectionError("private payload"), "transport_unavailable"),
    ],
)
def test_failure_reason_is_categorical_without_exception_payload(error, reason, caplog):
    error.args = ("private payload",)
    result = runtime.log_and_format_error("get_chat", error, chat_id=987654321)
    assert f"reason: {reason}" in result
    assert "code: CHAT-ERR-" in result
    assert "private payload" not in result + caplog.text
    assert "987654321" not in result + caplog.text


@pytest.mark.asyncio
async def test_exhausted_resolution_is_distinct_from_arbitrary_value_error(monkeypatch):
    async def fail(*args):
        raise ValueError("private peer")

    async def ready(*args):
        pass

    monkeypatch.setattr(runtime, "ensure_connected", ready)
    with pytest.raises(ValueError) as caught:
        await runtime._resolve_with_retries(
            "get_entity", -100123, SimpleNamespace(get_entity=fail, get_dialogs=ready), "entity"
        )
    result = runtime.log_and_format_error("get_chat", caught.value)
    assert "reason: peer_unresolved" in result
    assert "private peer" not in result
    assert "reason: peer_unresolved" not in runtime.log_and_format_error(
        "get_chat", ValueError("x")
    )


@pytest.mark.asyncio
async def test_get_chat_exposes_native_migration_without_access_hash(monkeypatch):
    entity = types.Chat(
        id=123,
        title="legacy",
        photo=types.ChatPhotoEmpty(),
        participants_count=0,
        date=None,
        version=1,
        deactivated=True,
        migrated_to=types.InputChannel(channel_id=456, access_hash=987654321),
    )

    async def resolve(*args):
        return entity

    monkeypatch.setattr(chats, "resolve_entity", resolve)
    monkeypatch.setattr(chats, "get_client", lambda *args: object())
    result = await chats.get_chat(chat_id=-123)
    data = json.loads(result.split("\n\n")[0])
    assert data["id"] == -123
    assert data["migrated_to_chat_id"] == -1000000000456
    assert data["deactivated"] is True
    assert "987654321" not in result
    assert "access_hash" not in result


def test_unresolved_user_preserves_user_namespace():
    from telegram_mcp.tools.folders import _unresolved_peer

    row = _unresolved_peer(
        types.InputPeerUser(user_id=123, access_hash=987654321), ValueError("x")
    )
    assert row["id"] == 123
    assert row["type"] == "User"
    assert "987654321" not in json.dumps(row)


@pytest.mark.parametrize("peers_field", ["include_peers", "exclude_peers", "pinned_peers"])
@pytest.mark.asyncio
async def test_folder_failure_keeps_exact_id_and_omits_access_hash(monkeypatch, peers_field):
    from telegram_mcp.tools import folders

    peer = types.InputPeerChannel(channel_id=456, access_hash=987654321)
    folder = types.DialogFilter(
        id=2,
        title=types.TextWithEntities(text="scope", entities=[]),
        pinned_peers=[],
        include_peers=[],
        exclude_peers=[],
    )
    setattr(folder, peers_field, [peer])

    async def client(request):
        return SimpleNamespace(filters=[folder])

    async def fail(*args):
        raise errors.ChannelPrivateError(request=None)

    monkeypatch.setattr(folders, "get_client", lambda *args: client)
    monkeypatch.setattr(folders, "ensure_connected", AsyncMock())
    monkeypatch.setattr(folders, "resolve_entity", fail)
    result = await folders.get_folder(folder_id=2)
    payload = json.loads(result.split("\n\n")[0])
    key = {
        "include_peers": "included_chats",
        "exclude_peers": "excluded_chats",
        "pinned_peers": "pinned_chats",
    }[peers_field]
    row = payload[key][0]
    assert row["id"] == -1000000000456
    assert row["resolution_error"] == "source_access_denied"
    assert "987654321" not in result
    assert "access_hash" not in result


@pytest.mark.asyncio
async def test_folder_reports_native_deactivated_group(monkeypatch):
    from telegram_mcp.tools import folders

    entity = types.Chat(
        id=123,
        title="legacy",
        photo=types.ChatPhotoEmpty(),
        participants_count=0,
        date=None,
        version=1,
        deactivated=True,
    )
    folder = types.DialogFilter(
        id=2,
        title=types.TextWithEntities(text="scope", entities=[]),
        pinned_peers=[],
        include_peers=[types.InputPeerChat(123)],
        exclude_peers=[],
    )

    async def client(request):
        return SimpleNamespace(filters=[folder])

    async def resolve(*args):
        return entity

    monkeypatch.setattr(folders, "get_client", lambda *args: client)
    monkeypatch.setattr(folders, "ensure_connected", AsyncMock())
    monkeypatch.setattr(folders, "resolve_entity", resolve)
    result = json.loads((await folders.get_folder(folder_id=2)).split("\n\n")[0])
    assert result["included_chats"][0]["deactivated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("restricted", [False, True])
async def test_paused_peer_membership_does_not_resolve_it(monkeypatch, restricted):
    if restricted:
        monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "123")
    from telegram_mcp.tools import folders

    peer = types.InputPeerChannel(channel_id=456, access_hash=987654321)
    folder = types.DialogFilter(
        id=2,
        title=types.TextWithEntities(text="scope", entities=[]),
        pinned_peers=[peer],
        include_peers=[peer],
        exclude_peers=[peer],
    )

    async def client(request):
        return SimpleNamespace(filters=[folder])

    async def forbidden(*args):
        pytest.fail("paused peer must not be resolved")

    monkeypatch.setattr(folders, "get_client", lambda *args: client)
    monkeypatch.setattr(folders, "ensure_connected", AsyncMock())
    monkeypatch.setattr(folders, "resolve_entity", forbidden)
    result = json.loads(
        (await folders.get_folder(folder_id=2, skip_resolve_ids=[-1000000000456])).split("\n\n")[0]
    )
    for kind in ("included_chats", "excluded_chats", "pinned_chats"):
        if restricted:
            assert result[kind] == []
            continue
        assert result[kind][0]["id"] == -1000000000456
        assert result[kind][0]["resolution_skipped"] is True
        assert "resolution_error" not in result[kind][0]
    assert "access_hash" not in json.dumps(result)


@pytest.mark.asyncio
async def test_folder_batches_deduplicate_marked_peers_and_skip_paused_ids(monkeypatch):
    from telegram_mcp.tools import folders

    peers = [types.InputPeerUser(i, 0) for i in range(1, 53)]
    folder = SimpleNamespace(include_peers=peers, pinned_peers=peers[:3])

    async def lookup(batch):
        return [types.User(id=p.user_id) for p in batch]

    client = SimpleNamespace(get_entity=AsyncMock(side_effect=lookup))
    monkeypatch.setattr(folders, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(folders, "is_chat_blocklist_enabled", lambda: False)
    resolved = await folders._resolve_folder_peers(folder, client, {52})
    assert list(resolved) == list(range(1, 52))
    assert [len(call.args[0]) for call in client.get_entity.await_args_list] == [50, 1]
