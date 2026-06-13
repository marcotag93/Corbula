"""Upload local content into a folder's bound Telegram channel.

The folder→channel link is resolved by :class:`FolderService` (the folder's own
``upload_chat_id`` or the nearest ancestor's). The actual send is delegated to
:class:`TelegramWriter`, the only write-capable surface in the app. After a
successful upload the new message is auto-linked back into the folder so it
shows up immediately.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO

from ..telegram.uploader import TelegramWriter
from .folder_service import FolderItemDTO, FolderService
from .storage_service import StorageService

# Live Telegram-send progress per client-chosen token: token -> (sent, total).
# Entries exist only while an upload is in flight; the GUI polls them.
_progress: dict[str, tuple[int, int]] = {}


def upload_progress(token: str) -> tuple[int, int]:
    """(sent, total) bytes for an in-flight upload; (0, 0) when unknown."""
    return _progress.get(token, (0, 0))


class UploadChannelNotSetError(Exception):
    """The folder (and its ancestors) has no bound upload channel."""


_BYTES_PER_UNIT = 1024


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < _BYTES_PER_UNIT or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= _BYTES_PER_UNIT
    return f"{size:.1f} TiB"


class FileTooLargeError(Exception):
    """The file exceeds Telegram's per-file upload limit for this account."""

    def __init__(self, size: int, limit: int) -> None:
        self.size = size
        self.limit = limit
        super().__init__(
            f"File is {_format_size(size)}; exceeds Telegram's {_format_size(limit)} upload limit."
        )


class StorageLimitExceededError(Exception):
    """The upload would push the library past the user-set storage limit."""

    def __init__(self, size: int, used: int, limit: int) -> None:
        self.size = size
        self.used = used
        self.limit = limit
        super().__init__(
            f"Upload of {_format_size(size)} would exceed the "
            f"{_format_size(limit)} storage limit ({_format_size(used)} used)."
        )


@dataclass(slots=True, frozen=True)
class UploadResult:
    chat_id: int
    message_id: int
    item: FolderItemDTO | None


class UploadService:
    def __init__(
        self,
        writer: TelegramWriter | None = None,
        folders: FolderService | None = None,
        storage: StorageService | None = None,
    ) -> None:
        self._writer = writer or TelegramWriter()
        self._folders = folders or FolderService()
        self._storage = storage or StorageService(folders=self._folders)

    async def upload_to_folder(
        self,
        folder_id: int,
        stream: BinaryIO,
        file_name: str,
        size: int,
        progress_token: str | None = None,
    ) -> UploadResult:
        chat_id = await self._folders.resolve_upload_channel(folder_id)
        if chat_id is None:
            raise UploadChannelNotSetError
        limit = await self._writer.max_upload_size()
        if size > limit:
            # Re-query once before rejecting, in case the account was upgraded
            # to Premium (4 GiB) since the cap was cached.
            limit = await self._writer.max_upload_size(refresh=True)
            if size > limit:
                raise FileTooLargeError(size, limit)
        usage = await self._storage.usage()
        if usage.limit_bytes > 0 and usage.used_bytes + size > usage.limit_bytes:
            raise StorageLimitExceededError(size, usage.used_bytes, usage.limit_bytes)
        progress: Callable[[int, int], None] | None = None
        if progress_token is not None:
            token = progress_token

            def progress(sent: int, total: int) -> None:
                _progress[token] = (int(sent), int(total))

        try:
            message_id = await self._writer.upload_file(
                chat_id, stream, file_name, progress=progress
            )
        finally:
            if progress_token is not None:
                _progress.pop(progress_token, None)
        item = await self._folders.link_message(folder_id, chat_id, message_id)
        return UploadResult(chat_id=chat_id, message_id=message_id, item=item)
