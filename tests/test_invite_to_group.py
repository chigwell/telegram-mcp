"""Tests for invite_to_group: basic groups vs channels/supergroups.

Regression guard: invite_to_group unconditionally used
channels.InviteToChannelRequest, which fails on basic (non-super) groups —
the entity cannot be cast to InputChannel. Basic groups must be handled via
messages.AddChatUserRequest, one user at a time.
"""

from types import SimpleNamespace

import pytest
from telethon.errors import rpcerrorlist
from telethon.tl import functions, types

from telegram_mcp.tools import groups


class FakeInviteClient:
    """Records every raw request; optionally raises per-user errors for
    AddChatUserRequest to simulate already-participant / privacy failures."""

    def __init__(self, add_user_errors=None, missing=(), already=()):
        self.requests = []
        self.add_user_errors = add_user_errors or {}
        self.missing = set(missing)
        self.already = set(already)

    def _invited_users(self, user_ids):
        # Telethon >= 1.45 answers both invite requests with messages.InvitedUsers:
        # no .users/.count. Refused users (privacy, premium-only) come back in
        # missing_invitees, not as an error. A real add into a supergroup carries a
        # "X added Y" service message; a user already in the group yields nothing.
        added = [u for u in user_ids if u not in self.missing and u not in self.already]
        service = SimpleNamespace(
            message=SimpleNamespace(action=types.MessageActionChatAddUser(users=added))
        )
        return types.messages.InvitedUsers(
            updates=types.Updates(
                updates=[service] if added else [], users=[], chats=[], date=None, seq=0
            ),
            missing_invitees=[
                types.MissingInvitee(user_id=u) for u in user_ids if u in self.missing
            ],
        )

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.messages.AddChatUserRequest):
            err = self.add_user_errors.get(request.user_id.id)
            if err is not None:
                raise err
            return self._invited_users([request.user_id.id])
        if isinstance(request, functions.channels.InviteToChannelRequest):
            return self._invited_users([u.id for u in request.users])
        raise AssertionError(f"unexpected request: {request!r}")


def _patch(monkeypatch, client, entity_map):
    async def fake_resolve(entity_id, cl):
        return entity_map[entity_id]

    monkeypatch.setattr(groups, "get_client", lambda account=None: client)
    monkeypatch.setattr(groups, "resolve_entity", fake_resolve)


@pytest.mark.asyncio
async def test_basic_group_invites_via_add_chat_user(monkeypatch):
    # A basic group resolves to telethon Chat (not Channel); a plain namespace
    # stands in for it since the code only branches on isinstance(entity, Channel).
    group = SimpleNamespace(id=555, title="Basic\nGroup\x00")
    users = {user_id: SimpleNamespace(id=user_id) for user_id in range(41, 46)}
    client = FakeInviteClient(
        add_user_errors={
            42: rpcerrorlist.UserAlreadyParticipantError(request=None),
            43: rpcerrorlist.UserPrivacyRestrictedError(request=None),
            45: rpcerrorlist.UserNotMutualContactError(request=None),
        },
        missing={44},
    )
    _patch(monkeypatch, client, {555: group, **users})

    result = await groups.invite_to_group(group_id=555, user_ids=list(users), account=None)

    # Every user goes through messages.AddChatUser, never channels.InviteToChannel
    assert all(isinstance(r, functions.messages.AddChatUserRequest) for r in client.requests)
    assert [r.user_id.id for r in client.requests] == [41, 42, 43, 44, 45]
    assert all(r.chat_id == 555 and r.fwd_limit == 100 for r in client.requests)

    assert result == (
        "Successfully invited 1 users to Basic Group (1 already a participant) "
        "(failed: 43: UserPrivacyRestrictedError; 45: UserNotMutualContactError) "
        "(not added: 44)"
    )


@pytest.mark.asyncio
async def test_channel_still_uses_invite_to_channel(monkeypatch):
    channel = types.Channel(id=777, title="Announcements", photo=None, date=None)
    u1, u2 = SimpleNamespace(id=41), SimpleNamespace(id=42)
    client = FakeInviteClient()
    _patch(monkeypatch, client, {777: channel, 41: u1, 42: u2})

    result = await groups.invite_to_group(group_id=777, user_ids=[41, 42], account=None)

    assert len(client.requests) == 1
    assert isinstance(client.requests[0], functions.channels.InviteToChannelRequest)
    assert client.requests[0].channel is channel
    assert client.requests[0].users == [u1, u2]
    assert result == "Successfully invited 2 users to Announcements"


@pytest.mark.asyncio
async def test_channel_reports_missing_invitees(monkeypatch):
    channel = types.Channel(id=777, title="Announcements", photo=None, date=None)
    u1, u2, u3 = SimpleNamespace(id=41), SimpleNamespace(id=42), SimpleNamespace(id=43)
    client = FakeInviteClient(missing={43}, already={42})
    _patch(monkeypatch, client, {777: channel, 41: u1, 42: u2, 43: u3})

    result = await groups.invite_to_group(group_id=777, user_ids=[41, 42, 43], account=None)

    assert result == (
        "Successfully invited 1 users to Announcements "
        "(1 already a participant) (not added: 43)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("has_add_action", [False, True])
async def test_channel_counts_add_actions_or_falls_back_to_missing_invitees(
    monkeypatch, has_add_action
):
    channel = types.Channel(id=777, title="Announcements", photo=None, date=None)
    user_ids = [41, 42, 43]
    client = FakeInviteClient()
    updates = [
        SimpleNamespace(),
        SimpleNamespace(
            message=SimpleNamespace(
                action=types.MessageActionChatCreate(title="Announcements", users=[41, 42])
            )
        ),
    ]
    if has_add_action:
        updates.append(
            SimpleNamespace(
                message=SimpleNamespace(action=types.MessageActionChatAddUser(users=[41]))
            )
        )
    response = types.messages.InvitedUsers(
        updates=types.Updates(updates=updates, users=[], chats=[], date=None, seq=0),
        missing_invitees=[types.MissingInvitee(user_id=43)],
    )
    monkeypatch.setattr(client, "_invited_users", lambda ids: response)
    _patch(
        monkeypatch,
        client,
        {777: channel, **{uid: SimpleNamespace(id=uid) for uid in user_ids}},
    )

    result = await groups.invite_to_group(group_id=777, user_ids=user_ids)

    (request,) = client.requests
    assert isinstance(request, functions.channels.InviteToChannelRequest)
    assert [user.id for user in request.users] == user_ids
    assert result == (
        "Successfully invited 1 users to Announcements (1 already a participant) (not added: 43)"
        if has_add_action
        else "Successfully invited 2 users to Announcements (not added: 43)"
    )


@pytest.mark.asyncio
async def test_basic_group_reports_missing_invitees(monkeypatch):
    group = SimpleNamespace(id=555, title="Basic Group")
    u1, u2 = SimpleNamespace(id=41), SimpleNamespace(id=42)
    client = FakeInviteClient(missing={42})
    _patch(monkeypatch, client, {555: group, 41: u1, 42: u2})

    result = await groups.invite_to_group(group_id=555, user_ids=[41, 42], account=None)

    assert result == "Successfully invited 1 users to Basic Group (not added: 42)"


@pytest.mark.asyncio
async def test_channel_does_not_count_existing_members_as_invited(monkeypatch):
    channel = types.Channel(id=777, title="Announcements", photo=None, date=None)
    u1, u2 = SimpleNamespace(id=41), SimpleNamespace(id=42)
    client = FakeInviteClient(already={42})
    _patch(monkeypatch, client, {777: channel, 41: u1, 42: u2})

    result = await groups.invite_to_group(group_id=777, user_ids=[41, 42], account=None)

    assert result == ("Successfully invited 1 users to Announcements (1 already a participant)")


@pytest.mark.asyncio
@pytest.mark.parametrize("is_channel", [False, True], ids=["basic-group", "channel"])
@pytest.mark.parametrize("outcome", ["empty", "already", "missing"])
async def test_zero_invites_preserve_summary_and_request_order(monkeypatch, is_channel, outcome):
    title = "Group\nname\x00"
    entity = (
        types.Channel(id=555, title=title, photo=None, date=None)
        if is_channel
        else SimpleNamespace(id=555, title=title)
    )
    user_ids = [] if outcome == "empty" else [43, 41]
    client = FakeInviteClient(
        missing=user_ids if outcome == "missing" else (),
        already=user_ids if outcome == "already" else (),
        add_user_errors=(
            {uid: rpcerrorlist.UserAlreadyParticipantError(request=None) for uid in user_ids}
            if outcome == "already"
            else {}
        ),
    )
    _patch(
        monkeypatch,
        client,
        {555: entity, **{uid: SimpleNamespace(id=uid) for uid in user_ids}},
    )

    result = await groups.invite_to_group(group_id=555, user_ids=user_ids)

    suffix = {
        "empty": "",
        "already": " (2 already a participant)",
        "missing": " (not added: 43, 41)",
    }[outcome]
    assert result == "Successfully invited 0 users to Group name" + suffix
    if is_channel:
        (request,) = client.requests
        assert isinstance(request, functions.channels.InviteToChannelRequest)
        assert request.channel is entity
        assert [user.id for user in request.users] == user_ids
    else:
        assert all(isinstance(r, functions.messages.AddChatUserRequest) for r in client.requests)
        assert [r.user_id.id for r in client.requests] == user_ids
        assert all(r.chat_id == 555 and r.fwd_limit == 100 for r in client.requests)


@pytest.mark.asyncio
async def test_unknown_invitee_stops_before_sending_requests(monkeypatch):
    client = FakeInviteClient()
    resolved = []

    async def resolve(identifier, cl):
        resolved.append(identifier)
        if identifier == 42:
            raise ValueError("Unknown user")
        return SimpleNamespace(id=identifier)

    monkeypatch.setattr(groups, "get_client", lambda account=None: client)
    monkeypatch.setattr(groups, "resolve_entity", resolve)

    result = await groups.invite_to_group(group_id=555, user_ids=[41, 42, 43])

    assert result == "Error: A requested user could not be found."
    assert resolved == [555, 41, 42]
    assert client.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "expected"),
    [
        (
            rpcerrorlist.UserNotMutualContactError,
            "Error: Cannot invite users who are not mutual contacts. "
            "Please ensure the users are in your contacts and have added you back.",
        ),
        (
            rpcerrorlist.UserPrivacyRestrictedError,
            "Error: One or more users have privacy settings that prevent you from adding them.",
        ),
    ],
)
async def test_channel_invite_error_is_reported_after_one_request(
    monkeypatch, error_type, expected
):
    channel = types.Channel(id=777, title="Announcements", photo=None, date=None)
    user = SimpleNamespace(id=41)
    requests = []

    async def fail(request):
        requests.append(request)
        raise error_type(request=request)

    _patch(monkeypatch, fail, {777: channel, 41: user})
    result = await groups.invite_to_group(group_id=777, user_ids=[41])

    assert result == expected
    assert len(requests) == 1
    assert isinstance(requests[0], functions.channels.InviteToChannelRequest)
    assert requests[0].channel is channel
    assert requests[0].users == [user]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_start"),
    [
        (rpcerrorlist.InputUserDeactivatedError(request=None), "An error occurred"),
        (rpcerrorlist.FloodWaitError(request=None, capture=30), "Rate limit exceeded (FloodWait)"),
        (ConnectionError("lost"), "An error occurred"),
    ],
    ids=["refused-user", "flood-wait", "connection"],
)
async def test_basic_group_error_reports_progress(monkeypatch, error, expected_start):
    group = SimpleNamespace(id=555, title="Basic\nGroup\x00")
    users = {user_id: SimpleNamespace(id=user_id) for user_id in range(41, 48)}
    client = FakeInviteClient(
        add_user_errors={
            42: rpcerrorlist.UserAlreadyParticipantError(request=None),
            43: rpcerrorlist.UserPrivacyRestrictedError(request=None),
            45: error,
        },
        missing={44},
    )
    _patch(monkeypatch, client, {555: group, **users})

    result = await groups.invite_to_group(group_id=555, user_ids=list(users))

    # The loop stops at the error: a flood wait must not be followed by more requests.
    assert [r.user_id.id for r in client.requests] == [41, 42, 43, 44, 45]
    assert result.startswith(expected_start)
    assert result.endswith(
        " Before that, invited 1 users to Basic Group (1 already a participant) "
        "(failed: 43: UserPrivacyRestrictedError) (not added: 44). "
        "Stopped at user 45, whose invitation is not confirmed. Not attempted: 46, 47."
    )


@pytest.mark.asyncio
async def test_basic_group_error_on_last_user_lists_nothing_unattempted(monkeypatch):
    group = SimpleNamespace(id=555, title="Basic Group")
    client = FakeInviteClient(
        add_user_errors={42: rpcerrorlist.ChatAdminRequiredError(request=None)}
    )
    _patch(
        monkeypatch,
        client,
        {555: group, 41: SimpleNamespace(id=41), 42: SimpleNamespace(id=42)},
    )

    result = await groups.invite_to_group(group_id=555, user_ids=[41, 42])

    assert result.endswith(
        " Before that, invited 1 users to Basic Group. "
        "Stopped at user 42, whose invitation is not confirmed."
    )


@pytest.mark.asyncio
async def test_basic_group_error_on_only_user_stays_plain(monkeypatch):
    group = SimpleNamespace(id=555, title="Basic Group")
    error = rpcerrorlist.InputUserDeactivatedError(request=None)
    client = FakeInviteClient(add_user_errors={41: error})
    _patch(monkeypatch, client, {555: group, 41: SimpleNamespace(id=41)})

    result = await groups.invite_to_group(group_id=555, user_ids=[41])

    assert result == groups.log_and_format_error("invite_to_group", error)
