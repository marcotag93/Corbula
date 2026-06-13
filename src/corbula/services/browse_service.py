"""Unified browsing — chats, messages, virtual folders."""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..telegram.readers import DialogInfo, MessageInfo, MessagePage, TelegramReader
from .folder_service import FolderItemDTO, FolderService

# Short cache over the resolved bookmark library so repeated keystroke searches
# don't re-resolve every linked message (matches StorageService's TTL pattern).
_LIBRARY_TTL = 5.0


@dataclass(slots=True, frozen=True)
class FolderListing:
    folder_id: int
    items: list[MessageInfo]
    missing: list[FolderItemDTO]


@dataclass(slots=True, frozen=True)
class LibraryHit:
    """A bookmarked message plus the folder(s) that link it."""

    message: MessageInfo
    folder_ids: list[int]


def _media_kind(mime: str | None) -> str:
    m = (mime or "").lower()
    if m.startswith("image/"):
        return "image"
    if m.startswith("video/"):
        return "video"
    if m.startswith("audio/"):
        return "audio"
    return "doc"


class BrowseService:
    def __init__(
        self,
        reader: TelegramReader | None = None,
        folders: FolderService | None = None,
    ) -> None:
        self._reader = reader or TelegramReader()
        self._folders = folders or FolderService()
        self._library_cache: list[LibraryHit] | None = None
        self._library_cached_at = 0.0

    async def list_chats(self, limit: int = 200, force_refresh: bool = False) -> list[DialogInfo]:
        return await self._reader.list_dialogs(
            limit=limit, owned_channels_only=True, force_refresh=force_refresh
        )

    async def get_saved_messages(self) -> DialogInfo | None:
        return await self._reader.get_saved_messages()

    async def list_chat_page(
        self,
        chat_id: int,
        offset_id: int = 0,
        limit: int = 50,
        media_only: bool = True,
        search: str | None = None,
    ) -> MessagePage:
        return await self._reader.list_chat_page(
            chat_id=chat_id,
            offset_id=offset_id,
            limit=limit,
            media_only=media_only,
            search=search,
        )

    async def list_folder_contents(self, folder_id: int) -> FolderListing:
        items = await self._folders.list_items(folder_id)
        resolved: list[MessageInfo] = []
        missing: list[FolderItemDTO] = []
        for item in items:
            info = await self._reader.resolve_message(item.chat_id, item.message_id)
            if info is None:
                missing.append(item)
            else:
                resolved.append(info)
        return FolderListing(folder_id=folder_id, items=resolved, missing=missing)

    async def _library(self) -> list[LibraryHit]:
        """Resolve every distinct bookmarked message once (cached for a short TTL).

        Read-only: resolution goes through the same ``resolve_message`` cache the
        Home graph and storage usage already use, so it adds no new Telegram load
        beyond what browsing the folders does.
        """
        now = time.monotonic()
        if self._library_cache is not None and now - self._library_cached_at < _LIBRARY_TTL:
            return self._library_cache
        folders_by_ref: dict[tuple[int, int], list[int]] = {}
        for folder in await self._folders.list_folders():
            for item in await self._folders.list_items(folder.id):
                folders_by_ref.setdefault((item.chat_id, item.message_id), []).append(folder.id)
        hits: list[LibraryHit] = []
        for (chat_id, message_id), folder_ids in folders_by_ref.items():
            info = await self._reader.resolve_message(chat_id, message_id)
            if info is not None:
                hits.append(LibraryHit(message=info, folder_ids=folder_ids))
        self._library_cache = hits
        self._library_cached_at = now
        return hits

    async def search_library(
        self,
        query: str = "",
        kinds: list[str] | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
        limit: int = 200,
    ) -> list[LibraryHit]:
        """Search bookmarked media across the whole library by name/type/size.

        Local-only and read-only — it filters the resolved library in memory and
        never queries Telegram for search.
        """
        q = query.strip().lower()
        kind_set = {k.strip().lower() for k in kinds} if kinds else None
        out: list[LibraryHit] = []
        for hit in await self._library():
            msg = hit.message
            if q and q not in (msg.file_name or "").lower() and q not in (msg.text or "").lower():
                continue
            if kind_set is not None and _media_kind(msg.mime_type) not in kind_set:
                continue
            size = msg.size or 0
            if min_size is not None and size < min_size:
                continue
            if max_size is not None and size > max_size:
                continue
            out.append(hit)
        out.sort(key=lambda h: h.message.date_iso, reverse=True)
        return out[:limit]
