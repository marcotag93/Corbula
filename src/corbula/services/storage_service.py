"""Bookmarked-library storage usage against the user-set limit.

Usage is the summed size of the distinct media linked into bookmark folders —
the same metric the Home graph sizes folders by — resolved through
:class:`TelegramReader` (read-only, 5-min cached). A short TTL cache keeps the
frequently-polled mount ``get_volume_info`` and the login warning off the hot
path. No Telegram writes here, so the read-only guard test stays green.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from ..services.folder_service import FolderService
from ..services.settings_service import STORAGE_LOW_BYTES, SettingsService
from ..telegram.readers import TelegramReader
from . import revision

_USAGE_TTL = 5.0  # seconds


@dataclass(slots=True, frozen=True)
class StorageUsageView:
    used_bytes: int
    limit_bytes: int
    free_bytes: int | None  # None when unlimited (limit_bytes == 0)
    low: bool
    over: bool


class StorageService:
    def __init__(
        self,
        folders: FolderService | None = None,
        reader: TelegramReader | None = None,
        settings: SettingsService | None = None,
    ) -> None:
        self._folders = folders or FolderService()
        self._reader = reader or TelegramReader()
        self._settings = settings or SettingsService()
        self._cached_used: int | None = None
        self._cached_at = 0.0
        self._cached_revision = -1
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        self._cached_used = None
        self._cached_at = 0.0
        self._cached_revision = -1

    async def usage(self) -> StorageUsageView:
        used = await self._used_bytes()
        limit = await self._settings.get_storage_limit()
        if limit <= 0:
            return StorageUsageView(
                used_bytes=used, limit_bytes=0, free_bytes=None, low=False, over=False
            )
        free = max(limit - used, 0)
        return StorageUsageView(
            used_bytes=used,
            limit_bytes=limit,
            free_bytes=free,
            low=free <= STORAGE_LOW_BYTES,
            over=used >= limit,
        )

    async def _collect_refs(self) -> set[tuple[int, int]]:
        refs: set[tuple[int, int]] = set()
        list_all = getattr(self._folders, "list_all_items", None)
        if callable(list_all):
            for item in await list_all():
                refs.add((item.chat_id, item.message_id))
            return refs
        for folder in await self._folders.list_folders():
            for item in await self._folders.list_items(folder.id):
                refs.add((item.chat_id, item.message_id))
        return refs

    async def _sum_sizes(self, refs: set[tuple[int, int]]) -> int:
        if not refs:
            return 0
        batch_fn = getattr(self._reader, "resolve_messages", None)
        if callable(batch_fn):
            resolved = await batch_fn(list(refs))
            return sum(msg.size for msg in resolved.values() if msg is not None and msg.size)
        total = 0
        for chat_id, message_id in refs:
            msg = await self._reader.resolve_message(chat_id, message_id)
            if msg is not None and msg.size:
                total += msg.size
        return total

    async def _used_bytes(self) -> int:
        rev = revision.current()
        if (
            self._cached_used is not None
            and self._cached_revision == rev
            and time.monotonic() - self._cached_at < _USAGE_TTL
        ):
            return self._cached_used
        async with self._lock:
            rev = revision.current()
            if (
                self._cached_used is not None
                and self._cached_revision == rev
                and time.monotonic() - self._cached_at < _USAGE_TTL
            ):
                return self._cached_used
            refs = await self._collect_refs()
            total = await self._sum_sizes(refs)
            self._cached_used = total
            self._cached_revision = rev
            self._cached_at = time.monotonic()
            return total
