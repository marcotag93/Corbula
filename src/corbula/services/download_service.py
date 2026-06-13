"""Background download queue with progress polling."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from ..config import Settings, get_settings
from ..telegram.readers import TelegramReader
from .settings_service import SettingsService

logger = logging.getLogger(__name__)

_UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\- ]+")
_MAX_NAME_LEN = 180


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

    async def start(
        self,
        chat_id: int,
        message_id: int,
        file_name: str | None = None,
    ) -> DownloadJob:
        downloads_dir = await self._settings_service.resolve_downloads_dir()
        safe = _sanitize_filename(file_name) or f"{chat_id}_{message_id}"
        dest = _unique_path(downloads_dir / safe)
        job = DownloadJob(
            id=uuid.uuid4().hex,
            chat_id=chat_id,
            message_id=message_id,
            dest_path=dest,
        )
        self._jobs[job.id] = job
        task = asyncio.create_task(self._run(job))
        self._tasks[job.id] = task

        def _forget(_task: asyncio.Task[None], job_id: str = job.id) -> None:
            self._tasks.pop(job_id, None)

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
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
        if job.status in (DownloadStatus.QUEUED, DownloadStatus.RUNNING):
            job.status = DownloadStatus.CANCELLED
        return True

    def reveal(self, job_id: str) -> Path | None:
        """Open the platform file manager at the job's download folder."""
        job = self._jobs.get(job_id)
        if job is None:
            return None
        target = job.dest_path if job.dest_path.exists() else job.dest_path.parent
        _open_in_file_manager(target)
        return target

    def open_file(self, job_id: str) -> Path | None:
        """Open the downloaded file in the host OS default application."""
        job = self._jobs.get(job_id)
        if job is None or not job.dest_path.exists():
            return None
        _open_with_default_app(job.dest_path)
        return job.dest_path

    async def list_files(self) -> list[LocalFileDTO]:
        """Files currently in the downloads folder, newest first."""
        downloads_dir = await self._settings_service.resolve_downloads_dir()
        found: list[tuple[float, LocalFileDTO]] = []
        try:
            with os.scandir(downloads_dir) as entries:
                for entry in entries:
                    if not entry.is_file() or entry.name.startswith("."):
                        continue
                    info = entry.stat()
                    stamp = datetime.fromtimestamp(info.st_mtime).isoformat(timespec="seconds")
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

    async def _local_path(self, name: str) -> Path | None:
        # Bare filenames only — a separator or ".." never escapes the folder.
        if not name or Path(name).name != name:
            return None
        downloads_dir = await self._settings_service.resolve_downloads_dir()
        target = downloads_dir / name
        return target if target.is_file() else None

    async def open_local(self, name: str) -> Path | None:
        """Open ``name`` from the downloads folder in the OS default app."""
        target = await self._local_path(name)
        if target is not None:
            _open_with_default_app(target)
        return target

    async def reveal_local(self, name: str) -> Path | None:
        """Reveal ``name`` from the downloads folder in the OS file manager."""
        target = await self._local_path(name)
        if target is not None:
            _open_in_file_manager(target)
        return target

    async def _run(self, job: DownloadJob) -> None:
        job.status = DownloadStatus.RUNNING

        async def progress(received: int, total: int) -> None:
            job.received = received
            job.total = total

        try:
            actual = await self._reader.download_file(
                chat_id=job.chat_id,
                message_id=job.message_id,
                dest=job.dest_path,
                progress_cb=progress,
            )
            if actual is None:
                job.status = DownloadStatus.ERROR
                job.error = "No downloadable media"
                return
            job.dest_path = Path(actual)
            job.status = DownloadStatus.DONE
        except asyncio.CancelledError:
            job.status = DownloadStatus.CANCELLED
            _remove_partial(job.dest_path)
            raise
        except Exception as exc:
            logger.exception("Download %s failed", job.id)
            job.status = DownloadStatus.ERROR
            job.error = str(exc)


def _sanitize_filename(name: str | None) -> str | None:
    if not name:
        return None
    base = Path(name).name
    cleaned = _UNSAFE_NAME_RE.sub("_", base).strip(" ._")
    if not cleaned:
        return None
    return cleaned[:_MAX_NAME_LEN]


def _remove_partial(dest: Path) -> None:
    """Best-effort cleanup of a half-written file after cancellation."""
    try:
        dest.unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not remove partial download %s", dest)


def _unique_path(dest: Path) -> Path:
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    counter = 1
    while True:
        candidate = dest.with_name(f"{stem} ({counter}){suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def _open_in_file_manager(path: Path) -> None:
    """Best-effort reveal of ``path`` in the host OS file manager."""
    try:
        if sys.platform.startswith("win"):
            if path.is_dir():
                os.startfile(str(path))
            else:
                subprocess.run(["explorer", f"/select,{path}"], check=False)
        elif sys.platform == "darwin":
            subprocess.run(["open", "-R", str(path)], check=False)
        else:
            target = path if path.is_dir() else path.parent
            subprocess.run(["xdg-open", str(target)], check=False)
    except OSError:
        logger.exception("Failed to reveal %s", path)


def _open_with_default_app(path: Path) -> None:
    """Best-effort open of ``path`` in the host OS default application.

    The bytes came from Telegram; this hands an untrusted file to the OS handler.
    It is user-initiated (explicit "open") and passes no shell string."""
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))
        elif sys.platform == "darwin":
            subprocess.run(["open", str(path)], check=False)
        else:
            subprocess.run(["xdg-open", str(path)], check=False)
    except OSError:
        logger.exception("Failed to open %s", path)
