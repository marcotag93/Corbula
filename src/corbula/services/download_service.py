"""Background download queue with progress polling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..config import Settings, get_settings
from ..telegram.readers import TelegramReader
from .settings_service import SettingsService

logger = logging.getLogger(__name__)

_UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\- ]+")
_MAX_NAME_LEN = 180
_MAX_FINISHED_JOBS = 200
_SPEED_SAMPLE_MIN_S = 0.25
_TERMINAL_STATUSES = frozenset({"done", "error", "cancelled"})


class DownloadActiveError(RuntimeError):
    """Raised when attempting to remove a download that is still active."""


class DownloadStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    CANCELLED = "cancelled"


@dataclass(slots=True, frozen=True)
class LocalFileDTO:
    name: str
    size: int
    mtime_iso: str


@dataclass(slots=True)
class DownloadJob:
    id: str
    chat_id: int
    message_id: int
    dest_path: Path
    status: DownloadStatus = DownloadStatus.QUEUED
    received: int = 0
    total: int = 0
    error: str | None = None
    speed_bps: int = 0
    created_at: float = field(default_factory=time.time)


class DownloadService:
    def __init__(
        self,
        reader: TelegramReader | None = None,
        settings: Settings | None = None,
        settings_service: SettingsService | None = None,
    ) -> None:
        self._reader = reader or TelegramReader()
        self._settings = settings or get_settings()
        self._settings_service = settings_service or SettingsService(settings=self._settings)
        self._jobs: dict[str, DownloadJob] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._sem: asyncio.Semaphore | None = None

    def _semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(1)
        return self._sem

    def _prune_jobs(self) -> None:
        finished = [
            job_id for job_id, job in self._jobs.items() if job.status.value in _TERMINAL_STATUSES
        ]
        overflow = len(finished) - _MAX_FINISHED_JOBS
        for job_id in finished[: max(0, overflow)]:
            self._jobs.pop(job_id, None)

    async def start(
        self,
        chat_id: int,
        message_id: int,
        file_name: str | None = None,
    ) -> DownloadJob:
        downloads_dir = await self._settings_service.resolve_downloads_dir()
        safe = _sanitize_filename(file_name) or f"{chat_id}_{message_id}"
        dest = await asyncio.to_thread(_unique_path, downloads_dir / safe)
        job = DownloadJob(
            id=uuid.uuid4().hex,
            chat_id=chat_id,
            message_id=message_id,
            dest_path=dest,
        )
        self._jobs[job.id] = job
        self._prune_jobs()
        task = asyncio.create_task(self._run(job))
        self._tasks[job.id] = task

        def _forget(done_task: asyncio.Task[None], job_id: str = job.id) -> None:
            self._tasks.pop(job_id, None)
            if done_task.cancelled() or job.status is DownloadStatus.CANCELLED:
                _remove_partial(job.dest_path)

        task.add_done_callback(_forget)
        return job

    def get(self, job_id: str) -> DownloadJob | None:
        return self._jobs.get(job_id)

    def list_jobs(self) -> list[DownloadJob]:
        return list(self._jobs.values())

    def cancel(self, job_id: str) -> bool:
        """Cancel an in-flight download. Returns False if the job is unknown."""
        job = self._jobs.get(job_id)
        if job is None:
            return False
        was_queued = job.status is DownloadStatus.QUEUED
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
        if job.status in (DownloadStatus.QUEUED, DownloadStatus.RUNNING):
            job.status = DownloadStatus.CANCELLED
            job.speed_bps = 0
        if was_queued:
            _remove_partial(job.dest_path)
        return True

    def remove(self, job_id: str) -> bool:
        """Remove a finished download from the tracked list.

        Returns False if unknown; raises :class:`DownloadActiveError` if active.
        """
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.status.value not in _TERMINAL_STATUSES:
            raise DownloadActiveError("Cannot remove an active download")
        self._jobs.pop(job_id, None)
        return True

    def clear_finished(self) -> int:
        """Drop all terminal download jobs from memory."""
        finished = [
            job_id for job_id, job in self._jobs.items() if job.status.value in _TERMINAL_STATUSES
        ]
        for job_id in finished:
            self._jobs.pop(job_id, None)
        return len(finished)

    async def cancel_all(self) -> None:
        """Cancel all in-flight downloads and clear tracked jobs (used on logout)."""
        tasks = [t for t in self._tasks.values() if not t.done()]
        for job in self._jobs.values():
            if job.status in (DownloadStatus.QUEUED, DownloadStatus.RUNNING):
                job.status = DownloadStatus.CANCELLED
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._jobs.clear()

    async def shutdown(self) -> None:
        """Cancel all active downloads cleanly on application exit."""
        await self.cancel_all()

    def reveal(self, job_id: str) -> Path | None:
        """Open the platform file manager at the job's download folder."""
        job = self._jobs.get(job_id)
        if job is None or job.status is not DownloadStatus.DONE:
            return None
        target = job.dest_path if job.dest_path.exists() else job.dest_path.parent
        _open_in_file_manager(target)
        return target

    def open_file(self, job_id: str) -> Path | None:
        """Open the downloaded file in the host OS default application."""
        job = self._jobs.get(job_id)
        if job is None or job.status is not DownloadStatus.DONE or not job.dest_path.exists():
            return None
        _open_with_default_app(job.dest_path)
        return job.dest_path

    async def list_files(self) -> list[LocalFileDTO]:
        """Files currently in the downloads folder, newest first."""
        downloads_dir = await self._settings_service.resolve_downloads_dir()
        active_paths = frozenset(
            job.dest_path.resolve(strict=False)
            for job in self._jobs.values()
            if job.status in (DownloadStatus.QUEUED, DownloadStatus.RUNNING)
        )
        return await asyncio.to_thread(_scan_downloads_dir, downloads_dir, active_paths)

    async def _local_path(self, name: str) -> Path | None:
        # Bare filenames only — reject traversal, separators, NUL, and NTFS ADS (":").
        if (
            not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or ":" in name
            or "\x00" in name
            or Path(name).name != name
        ):
            return None
        downloads_dir = (await self._settings_service.resolve_downloads_dir()).resolve()
        target = downloads_dir / name
        if target.is_symlink():
            return None
        try:
            resolved = target.resolve(strict=True)
        except OSError:
            return None
        if not resolved.is_relative_to(downloads_dir) or not resolved.is_file():
            return None
        return resolved

    async def open_local(self, name: str) -> Path | None:
        """Open ``name`` from the downloads folder in the OS default app."""
        target = await self._local_path(name)
        if target is not None:
            await asyncio.to_thread(_open_with_default_app, target)
        return target

    async def reveal_local(self, name: str) -> Path | None:
        """Reveal ``name`` from the downloads folder in the OS file manager."""
        target = await self._local_path(name)
        if target is not None:
            await asyncio.to_thread(_open_in_file_manager, target)
        return target

    async def _apply_inferred_extension(self, job: DownloadJob) -> None:
        if job.dest_path.suffix:
            return
        resolver = getattr(self._reader, "resolve_message", None)
        if not callable(resolver):
            return
        info = None
        with contextlib.suppress(Exception):
            info = await resolver(job.chat_id, job.message_id)
        mime = getattr(info, "mime_type", None) if info is not None else None
        ext = _extension_for_mime(mime)
        if not ext:
            return
        old_dest = job.dest_path
        new_dest = await asyncio.to_thread(_unique_path, old_dest.with_suffix(ext))
        job.dest_path = new_dest
        _remove_empty_placeholder(old_dest)

    async def _run(self, job: DownloadJob) -> None:
        try:
            async with self._semaphore():
                job.status = DownloadStatus.RUNNING
                await self._apply_inferred_extension(job)
                start_at = time.monotonic()
                sample_at = start_at
                sample_bytes = 0

                async def progress(received: int, total: int) -> None:
                    nonlocal sample_at, sample_bytes
                    job.received = received
                    job.total = total
                    now = time.monotonic()
                    dt = now - sample_at
                    if dt >= _SPEED_SAMPLE_MIN_S:
                        delta = received - sample_bytes
                        if delta >= 0:
                            job.speed_bps = int(delta / dt)
                        sample_at = now
                        sample_bytes = received
                    elif job.speed_bps == 0 and received > 0 and now > start_at:
                        job.speed_bps = int(received / (now - start_at))

                actual = await self._reader.download_file(
                    chat_id=job.chat_id,
                    message_id=job.message_id,
                    dest=job.dest_path,
                    progress_cb=progress,
                )
                if actual is None:
                    _remove_partial(job.dest_path)
                    job.status = DownloadStatus.ERROR
                    job.error = "No downloadable media"
                    return
                actual_path = Path(actual)
                if actual_path != job.dest_path:
                    _remove_empty_placeholder(job.dest_path)
                job.dest_path = actual_path
                job.status = DownloadStatus.DONE
        except asyncio.CancelledError:
            job.status = DownloadStatus.CANCELLED
            _remove_partial(job.dest_path)
            raise
        except Exception as exc:
            logger.exception("Download %s failed", job.id)
            _remove_partial(job.dest_path)
            job.status = DownloadStatus.ERROR
            job.error = str(exc)
        finally:
            job.speed_bps = 0
            self._prune_jobs()


def _extension_for_mime(mime_type: str | None) -> str | None:
    if not mime_type:
        return None
    cleaned = mime_type.split(";", 1)[0].strip().lower()
    if cleaned == "image/jpeg":
        return ".jpg"
    ext = mimetypes.guess_extension(cleaned, strict=False)
    if ext in (".jpe", ".jfif"):
        return ".jpg"
    return ext


def _sanitize_filename(name: str | None) -> str | None:
    if not name:
        return None
    base = Path(name).name
    cleaned = _UNSAFE_NAME_RE.sub("_", base).strip(" ._")
    if not cleaned:
        return None
    return cleaned[:_MAX_NAME_LEN]


def _scan_downloads_dir(downloads_dir: Path, active_paths: frozenset[Path]) -> list[LocalFileDTO]:
    found: list[tuple[float, LocalFileDTO]] = []
    try:
        with os.scandir(downloads_dir) as entries:
            for entry in entries:
                if not entry.is_file() or entry.name.startswith("."):
                    continue
                if Path(entry.path).resolve(strict=False) in active_paths:
                    continue
                info = entry.stat()
                stamp = datetime.fromtimestamp(info.st_mtime, tz=UTC).isoformat(timespec="seconds")
                found.append(
                    (
                        info.st_mtime,
                        LocalFileDTO(name=entry.name, size=info.st_size, mtime_iso=stamp),
                    )
                )
    except OSError:
        return []
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [dto for _, dto in found]


def _remove_partial(dest: Path) -> None:
    """Best-effort cleanup of a half-written file after cancellation or failure."""
    try:
        dest.unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not remove partial download %s", dest)


def _remove_empty_placeholder(dest: Path) -> None:
    with contextlib.suppress(OSError):
        if dest.is_file() and dest.stat().st_size == 0:
            dest.unlink(missing_ok=True)


def _unique_path(dest: Path) -> Path:
    """Atomically reserve a unique destination path via ``O_CREAT | O_EXCL``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    stem, suffix = dest.stem, dest.suffix
    counter = 0
    while True:
        candidate = dest if counter == 0 else dest.with_name(f"{stem} ({counter}){suffix}")
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            counter += 1
            continue
        os.close(fd)
        return candidate


def _spawn_detached(cmd: list[str]) -> None:
    kwargs: dict[str, Any] = {}
    if sys.platform.startswith("win"):
        flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) | int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        if flags:
            kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )


def _open_in_file_manager(path: Path) -> None:
    """Best-effort non-blocking reveal of ``path`` in the host OS file manager."""
    resolved = path.resolve(strict=False)
    try:
        if sys.platform.startswith("win"):
            if resolved.is_dir():
                os.startfile(str(resolved))
            else:
                _spawn_detached(["explorer", "/select,", str(resolved)])
        elif sys.platform == "darwin":
            _spawn_detached(["open", "-R", "--", str(resolved)])
        else:
            target = resolved if resolved.is_dir() else resolved.parent
            _spawn_detached(["xdg-open", str(target)])
    except OSError:
        logger.exception("Failed to reveal %s", path)


def _open_with_default_app(path: Path) -> None:
    """Best-effort non-blocking open of ``path`` in the host OS default application.

    The bytes came from Telegram; this hands an untrusted file to the OS handler.
    It is user-initiated (explicit "open") and passes no shell string."""
    resolved = path.resolve(strict=False)
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(resolved))
        elif sys.platform == "darwin":
            _spawn_detached(["open", "--", str(resolved)])
        else:
            _spawn_detached(["xdg-open", str(resolved)])
    except OSError:
        logger.exception("Failed to open %s", path)
