"""Bookmarked-library storage usage against the user-set limit.

Usage is the summed size of the distinct media linked into bookmark folders —
the same metric the Home graph sizes folders by — resolved through
:class:`TelegramReader` (read-only, 5-min cached). A short TTL cache keeps the
frequently-polled mount ``get_volume_info`` and the login warning off the hot
path. No Telegram writes here, so the read-only guard test stays green.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..services.folder_service import FolderService
from ..services.settings_service import STORAGE_LOW_BYTES, SettingsService
from ..telegram.readers import TelegramReader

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

    async def _used_bytes(self) -> int:
        now = time.monotonic()
        if self._cached_used is not None and now - self._cached_at < _USAGE_TTL:
            return self._cached_used
        refs: set[tuple[int, int]] = set()
        for folder in await self._folders.list_folders():
            for item in await self._folders.list_items(folder.id):
                refs.add((item.chat_id, item.message_id))
        total = 0
        for chat_id, message_id in refs:
            msg = await self._reader.resolve_message(chat_id, message_id)
            if msg is not None and msg.size:
                total += msg.size
        self._cached_used = total
        self._cached_at = now
        return total
