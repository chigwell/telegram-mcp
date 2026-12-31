"""Resolve peer photos from every source Telegram offers them through."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional

from telethon.tl import functions, types
from telethon.tl.types import User

AVATAR_SOURCE = "avatars"
MESSAGE_SOURCE = "messages"
PHOTO_SOURCES = (AVATAR_SOURCE, MESSAGE_SOURCE)
THUMBNAIL_TARGET_PIXELS = 320


class UnknownPhotoSource(ValueError):
    """Raised when a caller asks for a source that does not exist."""


@dataclass(frozen=True)
class PhotoReference:
    """One retrievable photo plus the identifier used to open it again."""

    identifier: int
    photo: Any
    is_current: bool
    taken_at: Optional[Any] = None
    caption: str = ""

    def describe(self) -> dict:
        described = {
            "id": self.identifier,
            "date": self.taken_at,
            "is_current": self.is_current,
        }
        if self.caption:
            described["caption"] = self.caption
        return described


def validate_source(source: str) -> str:
    normalised_source = (source or AVATAR_SOURCE).strip().lower()
    if normalised_source not in PHOTO_SOURCES:
        raise UnknownPhotoSource(
            f"Unknown photo source '{source}'. Expected one of: {', '.join(PHOTO_SOURCES)}."
        )
    return normalised_source


def current_avatar_id(entity: Any) -> Optional[int]:
    """Read the current avatar ID from the peer's photo metadata."""
    entity_photo = getattr(entity, "photo", None)
    return getattr(entity_photo, "photo_id", None)


def _peer_supports_native_avatar_history(entity: Any) -> bool:
    return isinstance(entity, User)


async def fetch_user_photo_page(client, user, limit: int, *, offset: int = 0):
    """Fetch one page of a user's avatars in Telegram's profile order."""
    return await client(
        functions.photos.GetUserPhotosRequest(user_id=user, offset=offset, max_id=0, limit=limit)
    )


def _avatar_reference(
    photo: Any, current_photo_id: Optional[int], *, date_source: Any
) -> PhotoReference:
    """Describe an avatar using the timestamp from its history entry."""
    identifier = photo.id
    return PhotoReference(
        identifier=identifier,
        photo=photo,
        is_current=identifier == current_photo_id,
        taken_at=getattr(date_source, "date", None),
    )


async def _list_user_avatar_references(client, entity, limit: int) -> List[PhotoReference]:
    retrieved = await fetch_user_photo_page(client, entity, limit)
    current_photo_id = current_avatar_id(entity)
    return [
        _avatar_reference(photo, current_photo_id, date_source=photo) for photo in retrieved.photos
    ]


async def _list_chat_avatar_references(client, entity, limit: int) -> List[PhotoReference]:
    service_messages = await client.get_messages(
        entity, limit=limit, filter=types.InputMessagesFilterChatPhotos()
    )
    current_photo_id = current_avatar_id(entity)

    references: List[PhotoReference] = []
    for message in service_messages:
        changed_photo = getattr(getattr(message, "action", None), "photo", None)
        if changed_photo is None:
            continue
        references.append(_avatar_reference(changed_photo, current_photo_id, date_source=message))
    return references


def _message_photo_reference(message: Any, photo: Any) -> PhotoReference:
    return PhotoReference(
        identifier=message.id,
        photo=photo,
        is_current=False,
        taken_at=getattr(message, "date", None),
        caption=getattr(message, "message", "") or "",
    )


async def _list_message_photo_references(client, entity, limit: int) -> List[PhotoReference]:
    photo_messages = await client.get_messages(
        entity, limit=limit, filter=types.InputMessagesFilterPhotos()
    )
    return [
        _message_photo_reference(message, message.photo)
        for message in photo_messages
        if getattr(message, "photo", None) is not None
    ]


async def list_photo_references(client, entity, source: str, limit: int) -> List[PhotoReference]:
    """List the newest ``limit`` photos of ``entity`` from the requested source."""
    resolved_source = validate_source(source)

    if resolved_source == MESSAGE_SOURCE:
        return await _list_message_photo_references(client, entity, limit)
    if _peer_supports_native_avatar_history(entity):
        return await _list_user_avatar_references(client, entity, limit)
    return await _list_chat_avatar_references(client, entity, limit)


async def find_photo_reference(
    client, entity, source: str, identifier: Optional[int], search_depth: int
) -> Optional[PhotoReference]:
    """Fetch a message photo directly, or search avatar history by photo id."""
    resolved_source = validate_source(source)
    if resolved_source == MESSAGE_SOURCE and identifier is not None:
        message = await client.get_messages(entity, ids=identifier)
        # `Message.photo` also exposes web-page preview images, but this id
        # space is defined by InputMessagesFilterPhotos, which only matches
        # attached photos (same convention as get_media_label).
        if not isinstance(getattr(message, "media", None), types.MessageMediaPhoto):
            return None
        photo = getattr(message, "photo", None)
        if photo is None:
            return None
        return _message_photo_reference(message, photo)

    references = await list_photo_references(client, entity, resolved_source, search_depth)
    if not references:
        return None
    if identifier is None:
        current_avatar = next((each for each in references if each.is_current), None)
        return current_avatar or references[0]
    return next((each for each in references if each.identifier == identifier), None)


def _thumbnail_size_type(photo: Any) -> Optional[str]:
    """Type of the size to download, not its index: Telethon sorts the sizes first."""
    available_sizes = getattr(photo, "sizes", None) or []
    selected_type = None
    for size in available_sizes:
        width = getattr(size, "w", 0) or 0
        if 0 < width <= THUMBNAIL_TARGET_PIXELS:
            selected_type = size.type
    return selected_type


async def download_photo_bytes(
    client, reference: PhotoReference, thumbnail: bool = False
) -> bytes:
    """Download one referenced photo straight to memory, never to disk."""
    if thumbnail:
        size_type = _thumbnail_size_type(reference.photo)
        if size_type is not None:
            downloaded = await client.download_media(reference.photo, file=bytes, thumb=size_type)
            if downloaded:
                return downloaded
    return await client.download_media(reference.photo, file=bytes)
