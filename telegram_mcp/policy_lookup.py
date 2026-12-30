"""Look up chats on Telegram for access rules that name them by username.

A saved ID carries no username, and neither does an update without its chat, so only
Telegram can tell whether such a rule applies. A chat stays unresolved when Telegram
gives no complete entity for exactly its marked ID, and must then be treated as hidden.

Lookups are sent in batches, and each request takes a slot of the account's floodgate
budget. A spent budget and a flood wait are raised, so no further request follows them.
"""

from typing import Any, Iterable, Optional, Union

from telethon import functions, types, utils

from telegram_mcp import runtime
from telegram_mcp.floodgate import TelegramRateLimitedError

RATE_LIMIT_ERRORS = (TelegramRateLimitedError, *runtime.FLOOD_WAIT_ERRORS)
IDS_PER_REQUEST = 100


def needs_username(marked_id: int) -> bool:
    """Whether the access rules cannot decide about a chat by its ID alone."""
    if utils.resolve_id(marked_id)[1] is types.PeerChat or runtime.is_chat_blocked(marked_id):
        return False  # Basic groups have no username.
    rules = runtime.get_effective_allowed_chat_ids()
    if rules is None or marked_id in rules:
        rules = runtime.get_blocked_chat_ids()
    return any(isinstance(rule, str) for rule in rules)


def is_complete(entity: Any, marked_id: int) -> bool:
    """Whether an entity is this chat and shows its usernames.

    A min entity may lack them, and a forbidden or empty one has none. The marked ID is
    compared because a user and a channel can have the same bare ID.
    """
    return (
        isinstance(entity, (types.User, types.Channel))
        and not entity.min
        and runtime.get_marked_id(entity) == marked_id
    )


async def _request_input(client: Any, peer: Union[int, Any]) -> Any:
    """InputUser or InputChannel for exactly this chat, or None. Sends no request."""
    if isinstance(peer, int):
        bare_id, kind = utils.resolve_id(peer)
        # The session finds a Peer by its marked ID, but a positive number as any kind.
        peer = await runtime._get_cached_input_peer(client, kind(bare_id))
        if kind is types.PeerUser and not isinstance(peer, types.InputPeerUser):
            return types.InputUser(bare_id, access_hash=0)  # Telegram accepts it for a contact.
    if isinstance(peer, types.InputPeerUser):
        return utils.get_input_user(peer)
    if isinstance(peer, types.InputPeerChannel):
        return utils.get_input_channel(peer)
    return None


async def look_up(
    client: Any, peers: Iterable[Union[int, Any]], account: Optional[str]
) -> dict[int, Any]:
    """Complete entities by marked ID. A chat that stays unresolved is left out.

    ``peers`` are marked IDs, or input peers where the caller has them.
    """
    wanted: set[int] = set()
    users: list[Any] = []
    channels: list[Any] = []
    for peer in peers:
        wanted.add(peer if isinstance(peer, int) else utils.get_peer_id(peer))
        request_input = await _request_input(client, peer)
        if isinstance(request_input, types.InputUser):
            users.append(request_input)
        elif request_input is not None:
            channels.append(request_input)

    found: dict[int, Any] = {}
    for request, inputs in (
        (functions.users.GetUsersRequest, users),
        (functions.channels.GetChannelsRequest, channels),
    ):
        for start in range(0, len(inputs), IDS_PER_REQUEST):
            wait = runtime.try_floodgate_budget_admission(account, "default")
            if wait:
                raise TelegramRateLimitedError(account or "default", "default", wait)
            try:
                answer = await client(request(inputs[start : start + IDS_PER_REQUEST]))
            except RATE_LIMIT_ERRORS:
                raise
            except Exception:
                continue
            for entity in getattr(answer, "chats", answer):
                marked_id = runtime.get_marked_id(entity)
                if marked_id in wanted and is_complete(entity, marked_id):
                    found[marked_id] = entity
    return found


async def shown_chat_ids(
    client: Any, marked_ids: Iterable[int], account: Optional[str] = None
) -> set[int]:
    """The IDs that the access rules let an answer name.

    The blocklist counts for action tools too: they may act on a blocked chat, but not
    show who it is. Only chats that a username rule can decide about are looked up.
    """
    ids = set(marked_ids)
    unsure = sorted(marked_id for marked_id in ids if needs_username(marked_id))
    found: dict[int, Any] = {}
    if unsure and client is not None:
        try:
            await runtime.ensure_connected(client)
        except RATE_LIMIT_ERRORS:
            raise
        except Exception:
            pass  # The requests fail as well, and the chats stay unresolved.
        found = await look_up(client, unsure, account or runtime._CURRENT_ACCOUNT.get())
    ids.difference_update(set(unsure) - set(found))
    return {
        marked_id
        for marked_id in ids
        if not runtime.is_chat_blocked(marked_id, found.get(marked_id))
        and runtime.is_chat_allowed(marked_id, found.get(marked_id))
    }
