import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from telethon import types, utils
from telethon.tl.functions.users import GetFullUserRequest

from telegram_mcp.tools import profile


class _Username:
    def __init__(self, username):
        self.username = username


class _RestrictionReason:
    def __init__(self, text):
        self.text = text


class _EntityPhoto:
    def __init__(self, photo_id):
        self.photo_id = photo_id


class _User:
    def __init__(self, **attributes):
        self.username = attributes.pop("username", None)
        for name, value in attributes.items():
            setattr(self, name, value)


class _FullUser:
    def __init__(self, **attributes):
        for name, value in attributes.items():
            setattr(self, name, value)


def test_additional_usernames_exclude_the_primary_one():
    user = _User(
        username="example_user",
        usernames=[_Username("example_user"), _Username("example_alias"), _Username("")],
    )

    assert profile._additional_usernames(user) == ["example_alias"]


def test_additional_usernames_are_empty_without_collectibles():
    assert profile._additional_usernames(_User(username="solo")) == []


def test_current_avatar_id_comes_from_the_entity_without_an_extra_call():
    assert profile._current_avatar_id(_User(photo=_EntityPhoto(1820385360168986609))) == (
        1820385360168986609
    )


def test_current_avatar_id_is_none_when_no_avatar_is_set():
    assert profile._current_avatar_id(_User()) is None


def test_trust_flags_only_report_what_is_set():
    assert profile._trust_flags(_User(scam=True, fake=False)) == {"scam": True}


def test_trust_flags_are_empty_for_an_ordinary_account():
    assert profile._trust_flags(_User()) == {}


def test_restriction_reasons_are_sanitized(monkeypatch):
    monkeypatch.setattr(profile, "sanitize_user_content", lambda text, max_length: "SANITIZED")
    user = _User(restricted=True, restriction_reason=[_RestrictionReason("spam")])

    flags = profile._trust_flags(user)

    assert flags["restricted"] is True
    assert flags["restriction_reasons"] == ["SANITIZED"]


def test_relationship_flags_report_mutual_contacts():
    flags = profile._relationship_flags(_User(contact=True, mutual_contact=True))

    assert flags == {"contact": True, "mutual_contact": True}


def test_business_profile_is_empty_for_a_personal_account():
    assert profile._business_profile(_FullUser()) == {}


def test_business_profile_surfaces_location_hours_and_intro(monkeypatch):
    monkeypatch.setattr(profile, "sanitize_user_content", lambda text, max_length: text)
    full_user = _FullUser(
        business_location=type("Location", (), {"address": "Via Bovisa 3, Milano"})(),
        business_work_hours=type("Hours", (), {"timezone_id": "Europe/Rome"})(),
        business_intro=type("Intro", (), {"title": "Studio", "description": "By appointment"})(),
    )

    assert profile._business_profile(full_user) == {
        "location": "Via Bovisa 3, Milano",
        "timezone": "Europe/Rome",
        "intro_title": "Studio",
        "intro_description": "By appointment",
    }


def test_birthday_format_including_hidden_year_and_missing_parts():
    assert profile._birthday_string(_FullUser()) is None
    assert profile._birthday_string(_FullUser(birthday=_FullUser(day=5, month=2, year=1991))) == (
        "1991-02-05"
    )
    assert profile._birthday_string(_FullUser(birthday=_FullUser(day=5, month=2))) == "--02-05"
    assert profile._birthday_string(_FullUser(birthday=_FullUser(day=5))) is None
    assert profile._birthday_string(_FullUser(birthday=_FullUser(day=0, month=2))) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("channel_id", "username", "lookup_error", "expected"),
    [
        (None, None, None, None),
        (42, "example_channel", None, "https://t.me/example_channel"),
        (42, None, None, "-1000000000042"),
        (42, None, ValueError("channel unavailable"), "-1000000000042"),
    ],
)
async def test_get_full_user_personal_channel(
    monkeypatch, channel_id, username, lookup_error, expected
):
    user = _User(id=7)
    client = AsyncMock(
        return_value=SimpleNamespace(
            users=[user],
            chats=[],
            full_user=_FullUser(about="Example", personal_channel_id=channel_id),
        )
    )
    client.get_entity.return_value = SimpleNamespace(username=username)
    client.get_entity.side_effect = lookup_error
    monkeypatch.setattr(profile, "get_client", lambda account: client)
    monkeypatch.setattr(profile, "ensure_connected", AsyncMock())
    monkeypatch.setattr(profile, "resolve_entity", AsyncMock(return_value=user))

    _, response = await profile.mcp.call_tool(
        "get_full_user", {"username": 7, "account": "default"}
    )

    result = json.loads(response["result"])
    assert result["personal_channel"] == expected
    assert result["bio"] == "Example"
    request = client.await_args.args[0]
    assert isinstance(request, GetFullUserRequest)
    assert request.id is user
    expected_calls = [call(request)]
    if channel_id is not None:
        expected_calls.append(call.get_entity(types.PeerChannel(channel_id)))
    assert client.mock_calls == expected_calls


@pytest.mark.asyncio
async def test_get_full_user_personal_channel_uses_peer_channel_and_chats(monkeypatch):
    user, raw_id = _User(id=7), 2012345678
    channel = types.Channel(
        id=raw_id, title="Alice", photo=types.ChatPhotoEmpty(), date=None, username="alice_blog"
    )

    async def strict_get_entity(entity):
        peer = utils.get_peer(entity)
        if isinstance(peer, types.PeerChannel) and peer.channel_id == raw_id:
            return SimpleNamespace(
                id=raw_id,
                username=None,
                usernames=[SimpleNamespace(username="alice_collectible", active=True)],
            )
        raise ValueError(f"Could not find the input entity for {peer}")

    client = AsyncMock(
        return_value=SimpleNamespace(
            users=[user],
            chats=[channel],
            full_user=_FullUser(about="", personal_channel_id=raw_id),
        )
    )
    client.get_entity.side_effect = strict_get_entity
    monkeypatch.setattr(profile, "get_client", lambda account: client)
    monkeypatch.setattr(profile, "ensure_connected", AsyncMock())
    monkeypatch.setattr(profile, "resolve_entity", AsyncMock(return_value=user))

    _, resp = await profile.mcp.call_tool("get_full_user", {"username": 7, "account": "default"})
    assert json.loads(resp["result"])["personal_channel"] == "https://t.me/alice_blog"
    client.get_entity.assert_not_called()

    client.return_value.chats = []
    _, resp = await profile.mcp.call_tool("get_full_user", {"username": 7, "account": "default"})
    assert json.loads(resp["result"])["personal_channel"] == "https://t.me/alice_collectible"
    client.get_entity.assert_awaited_once_with(types.PeerChannel(raw_id))
