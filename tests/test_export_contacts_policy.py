"""Regression tests for chat access policy enforcement in export_contacts."""

import json
from types import SimpleNamespace

import pytest
from telethon.tl.types import User

from telegram_mcp import folder_allowlist, runtime
from telegram_mcp.tools import contacts


@pytest.fixture(autouse=True)
def clean_policy(monkeypatch):
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_FOLDERS", raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    monkeypatch.setattr(folder_allowlist, "_members", {})
    folder_allowlist._parse_folder_ids.cache_clear()


def _install_fake_contacts(monkeypatch, users):
    class FakeContactsClient:
        async def __call__(self, request):
            return SimpleNamespace(users=users)

    async def fake_connected(client):
        pass

    monkeypatch.setattr(contacts, "get_client", lambda account=None: FakeContactsClient())
    monkeypatch.setattr(contacts, "ensure_connected", fake_connected)


@pytest.mark.asyncio
async def test_export_contacts_returns_all_without_policy(monkeypatch):
    users = [
        User(id=101, first_name="Alice", username="alice", phone="1111111"),
        User(id=202, first_name="Bob", username="bob", phone="2222222"),
    ]
    _install_fake_contacts(monkeypatch, users)

    result = json.loads(await contacts.export_contacts(account=None))

    assert [u["id"] for u in result] == [101, 202]


@pytest.mark.asyncio
async def test_export_contacts_respects_allowlist(monkeypatch):
    users = [
        User(id=101, first_name="Alice", username="alice", phone="1111111"),
        User(id=202, first_name="Bob", username="bob", phone="2222222"),
        User(id=303, first_name="Carol", username="carol", phone="3333333"),
    ]
    _install_fake_contacts(monkeypatch, users)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "101,@carol")

    result = json.loads(await contacts.export_contacts(account=None))

    assert [u["id"] for u in result] == [101, 303]
    assert "Bob" not in json.dumps(result)
    assert "2222222" not in json.dumps(result)


@pytest.mark.asyncio
async def test_export_contacts_respects_blocklist(monkeypatch):
    users = [
        User(id=42, first_name="Hidden", username="hidden", phone="4444444"),
        User(id=43, first_name="BlockedByName", username="secret_user", phone="5555555"),
        User(id=44, first_name="Visible", username="visible", phone="6666666"),
    ]
    _install_fake_contacts(monkeypatch, users)
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "42,@SECRET_USER")

    result = json.loads(await contacts.export_contacts(account=None))

    assert [u["id"] for u in result] == [44]
    raw = json.dumps(result)
    assert "Hidden" not in raw
    assert "BlockedByName" not in raw


@pytest.mark.asyncio
async def test_export_contacts_blocklist_overrides_allowlist(monkeypatch):
    users = [
        User(id=101, first_name="Alice", username="alice"),
        User(id=202, first_name="Bob", username="bob"),
    ]
    _install_fake_contacts(monkeypatch, users)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "101,202")
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@bob")

    result = json.loads(await contacts.export_contacts(account=None))

    assert [u["id"] for u in result] == [101]


@pytest.mark.asyncio
async def test_export_contacts_respects_folder_allowlist(monkeypatch):
    users = [
        User(id=101, first_name="InFolder", username="infolder"),
        User(id=202, first_name="OutsideFolder", username="outside"),
    ]
    _install_fake_contacts(monkeypatch, users)
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "2")
    monkeypatch.setattr(folder_allowlist, "_members", {"default": frozenset({101})})

    result = json.loads(await contacts.export_contacts(account=None))

    assert [u["id"] for u in result] == [101]


@pytest.mark.asyncio
async def test_export_contacts_returns_empty_json_list_when_all_filtered(monkeypatch):
    users = [
        User(id=202, first_name="Bob", username="bob"),
    ]
    _install_fake_contacts(monkeypatch, users)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "101")

    result = json.loads(await contacts.export_contacts(account=None))

    assert result == []
