"""Upload local content into a folder's bound Telegram channel.

The folder→channel link is resolved by :class:`FolderService` (the folder's own
``upload_chat_id`` or the nearest ancestor's). The actual send is delegated to
:class:`TelegramWriter`, the only write-capable surface in the app. After a
successful upload the new message is auto-linked back into the folder so it
shows up immediately.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, BinaryIO

from ..telegram.readers import ChatNotAllowedError, TelegramReader
from ..telegram.uploader import TelegramWriter
from .folder_service import FolderItemDTO, FolderService
from .storage_service import StorageService

# Live Telegram-send progress per client-chosen token: token -> (sent, total).
# Entries exist only while an upload is in flight; the GUI polls them.
_progress: dict[str, tuple[int, int]] = {}
_MAX_FINISHED_UPLOADS = 200
_SPEED_SAMPLE_MIN_S = 0.25
_TERMINAL_UPLOAD_STATUSES = frozenset({"done", "error", "cancelled"})


def upload_progress(token: str) -> tuple[int, int]:
    """(sent, total) bytes for an in-flight upload; (0, 0) when unknown."""
    return _progress.get(token, (0, 0))


class UploadStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    CANCELLED = "cancelled"


class UploadActiveError(RuntimeError):
    """Raised when attempting to remove an upload that is still active."""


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


@dataclass(slots=True)
class UploadJob:
    id: str
    folder_id: int
    file_name: str
    source: str = "gui"
    status: UploadStatus = UploadStatus.QUEUED
    sent: int = 0
    total: int = 0
    speed_bps: int = 0
    error: str | None = None
    chat_id: int | None = None
    message_id: int | None = None
    created_at: float = field(default_factory=time.time)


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
        reader: TelegramReader | None = None,
    ) -> None:
        self._writer = writer or TelegramWriter()
        self._folders = folders or FolderService()
        self._storage = storage or StorageService(folders=self._folders)
        self._reader = reader or TelegramReader()
        self._sem: asyncio.Semaphore | None = None
        self._jobs: dict[str, UploadJob] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    def _semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(1)
        return self._sem

    def _prune_jobs(self) -> None:
        finished = [
            job_id
            for job_id, job in self._jobs.items()
            if job.status.value in _TERMINAL_UPLOAD_STATUSES
        ]
        overflow = len(finished) - _MAX_FINISHED_UPLOADS
        for job_id in finished[: max(0, overflow)]:
            self._jobs.pop(job_id, None)

    def clear_cache(self) -> None:
        self._writer.clear_cache()

    def list_jobs(self) -> list[UploadJob]:
        return list(self._jobs.values())

    def get_job(self, job_id: str) -> UploadJob | None:
        return self._jobs.get(job_id)

    def active_mount_uploads(self) -> int:
        return sum(
            1
            for job in self._jobs.values()
            if job.source == "mount" and job.status in (UploadStatus.QUEUED, UploadStatus.RUNNING)
        )

    def cancel(self, job_id: str) -> bool:
        """Cancel a queued or running upload. Returns False if unknown."""
        job = self._jobs.get(job_id)
        if job is None:
            return False
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
        if job.status in (UploadStatus.QUEUED, UploadStatus.RUNNING):
            job.status = UploadStatus.CANCELLED
            job.speed_bps = 0
        return True

    def remove(self, job_id: str) -> bool:
        """Remove a finished upload from the queue. Raises if still active."""
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.status.value not in _TERMINAL_UPLOAD_STATUSES:
            raise UploadActiveError("Cannot remove an active upload")
        self._jobs.pop(job_id, None)
        return True

    def clear_finished(self) -> int:
        """Drop all terminal upload jobs from memory."""
        finished = [
            job_id
            for job_id, job in self._jobs.items()
            if job.status.value in _TERMINAL_UPLOAD_STATUSES
        ]
        for job_id in finished:
            self._jobs.pop(job_id, None)
        return len(finished)

    async def cancel_mount_uploads(self) -> int:
        """Cancel active mounted-drive uploads without disturbing GUI uploads."""
        current = asyncio.current_task()
        mount_ids = [
            job_id
            for job_id, job in self._jobs.items()
            if job.source == "mount" and job.status in (UploadStatus.QUEUED, UploadStatus.RUNNING)
        ]
        tasks: list[asyncio.Task[Any]] = []
        for job_id in mount_ids:
            job = self._jobs[job_id]
            job.status = UploadStatus.CANCELLED
            job.speed_bps = 0
            task = self._tasks.get(job_id)
            if task is not None and not task.done() and task is not current:
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(mount_ids)

    async def cancel_all(self) -> None:
        """Cancel all active uploads and clear tracked upload history."""
        current = asyncio.current_task()
        tasks = [t for t in self._tasks.values() if not t.done() and t is not current]
        for job in self._jobs.values():
            if job.status in (UploadStatus.QUEUED, UploadStatus.RUNNING):
                job.status = UploadStatus.CANCELLED
                job.speed_bps = 0
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._jobs.clear()

    async def shutdown(self) -> None:
        """Cancel active uploads cleanly on application exit."""
        await self.cancel_all()

    async def max_upload_size(self, *, refresh: bool = False) -> int:
        """Return Telegram's per-file upload cap for the signed-in account."""
        return await self._writer.max_upload_size(refresh=refresh)

    async def _check_storage_limit(self, size: int) -> None:
        usage = await self._storage.usage()
        if usage.limit_bytes > 0 and usage.used_bytes + size > usage.limit_bytes:
            raise StorageLimitExceededError(size, usage.used_bytes, usage.limit_bytes)

    def _make_progress_cb(
        self, job: UploadJob, progress_token: str | None
    ) -> Callable[[int, int], None] | None:
        if progress_token is None and job.source != "mount":
            return None
        start_at = time.monotonic()
        sample_at = start_at
        sample_bytes = 0

        def progress(sent: int, total: int) -> None:
            nonlocal sample_at, sample_bytes
            sent_i = int(sent)
            total_i = int(total)
            job.sent = sent_i
            if total_i > 0:
                job.total = total_i
            if progress_token is not None:
                _progress[progress_token] = (sent_i, total_i)
            now = time.monotonic()
            dt = now - sample_at
            if dt >= _SPEED_SAMPLE_MIN_S:
                delta = sent_i - sample_bytes
                if delta >= 0:
                    job.speed_bps = int(delta / dt)
                sample_at = now
                sample_bytes = sent_i
            elif job.speed_bps == 0 and sent_i > 0 and now > start_at:
                job.speed_bps = int(sent_i / (now - start_at))

        return progress

    async def upload_to_folder(
        self,
        folder_id: int,
        stream: BinaryIO,
        file_name: str,
        size: int,
        progress_token: str | None = None,
        *,
        source: str = "gui",
    ) -> UploadResult:
        chat_id = await self._folders.resolve_upload_channel(folder_id)
        if chat_id is None:
            raise UploadChannelNotSetError
        if not await self._reader.is_allowed_chat(chat_id):
            raise ChatNotAllowedError("Upload channel must be an owned channel or Saved Messages")
        limit = await self._writer.max_upload_size()
        if size > limit:
            # Re-query once before rejecting, in case the account was upgraded
            # to Premium (4 GiB) since the cap was cached.
            limit = await self._writer.max_upload_size(refresh=True)
            if size > limit:
                raise FileTooLargeError(size, limit)
        await self._check_storage_limit(size)

        job_id = (
            progress_token
            if (progress_token and progress_token not in self._tasks)
            else uuid.uuid4().hex
        )
        track_token = progress_token if (progress_token and job_id == progress_token) else None
        job = UploadJob(
            id=job_id,
            folder_id=folder_id,
            file_name=file_name,
            source=source if source in ("gui", "mount") else "gui",
            status=UploadStatus.QUEUED,
            total=max(0, size),
            chat_id=chat_id,
        )
        self._jobs[job_id] = job
        self._prune_jobs()
        current_task = asyncio.current_task()
        if current_task is not None:
            self._tasks[job_id] = current_task

        try:
            async with self._semaphore():
                await self._check_storage_limit(size)
                job.status = UploadStatus.RUNNING
                progress = self._make_progress_cb(job, track_token)
                message_id = await self._writer.upload_file(
                    chat_id, stream, file_name, progress=progress
                )
                item = await self._folders.link_message(folder_id, chat_id, message_id)
                self._storage.invalidate()
                job.message_id = message_id
                job.sent = job.total or max(0, size)
                job.status = UploadStatus.DONE
                return UploadResult(chat_id=chat_id, message_id=message_id, item=item)
        except asyncio.CancelledError:
            job.status = UploadStatus.CANCELLED
            raise
        except Exception as exc:
            job.status = UploadStatus.ERROR
            job.error = str(exc)
            raise
        finally:
            job.speed_bps = 0
            if self._tasks.get(job_id) is current_task:
                self._tasks.pop(job_id, None)
            if track_token is not None:
                _progress.pop(track_token, None)
            self._prune_jobs()
