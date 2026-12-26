"""On-disk thumbnail cache with single-flight downloads and size eviction.

Thumbnails are immutable per ``(chat_id, message_id)``, so a downloaded preview
is reused forever. Two concerns this module owns:

* **Single-flight** — a freshly opened grid fires many concurrent requests; if
  two race the *same* missing thumb they must share one download, not duplicate
  it (wasted Telegram pulls + a write race on the same path).
* **Concurrency cap** — distinct thumbs still fan out; a bounded semaphore caps
  how many download at once (the GUI analogue of the mount's ``DownloadThrottle``)
  so opening a large grid can't storm Telegram into a ``FloodWaitError``.
* **Eviction** — the cache would otherwise grow without bound. It is capped by
  ``Settings.thumbs_cache_max_bytes`` and swept oldest-first.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

logger = logging.getLogger(__name__)

_SWEEP_EVERY = 64  # run an eviction sweep once per this many new downloads
_LOW_WATER = 0.9  # evict down to this fraction of the cap once over it
_TOUCH_MIN_AGE = 3600.0  # throttle LRU mtime bumps to at most once per hour
_HEADER_SNIFF_BYTES = 12

Downloader = Callable[[Path], Awaitable[Path | None]]


def detect_image_media_type(path: Path) -> str:
    """Sniff image MIME type from leading magic bytes, defaulting to JPEG."""
    try:
        with path.open("rb") as fh:
            header = fh.read(_HEADER_SNIFF_BYTES)
    except OSError:
        return "image/jpeg"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(header) >= _HEADER_SNIFF_BYTES and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return "image/jpeg"


class ThumbnailCache:
    """Caches thumbnail files on disk, deduping downloads and bounding size."""

    def __init__(
        self,
        root: Path,
        max_bytes: int,
        max_concurrent: int = 3,
        touch_min_age: float = _TOUCH_MIN_AGE,
    ) -> None:
        self._root = root
        self._max_bytes = max_bytes
        self._max_concurrent = max_concurrent
        self._touch_min_age = max(0.0, touch_min_age)
        self._inflight: dict[tuple[int, int], asyncio.Future[Path | None]] = {}
        self._sem: asyncio.Semaphore | None = None
        self._writes_since_sweep = 0
        self._sweeping = False

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    def stats(self) -> tuple[int, int]:
        """Return ``(file_count, total_bytes)`` of cached thumbnails on disk."""
        files = 0
        total = 0
        stack = [self._root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.name.endswith(".jpg") and entry.is_file(
                                follow_symlinks=False
                            ):
                                files += 1
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return files, total

    def _semaphore(self) -> asyncio.Semaphore:
        # Created lazily so it binds to the running loop, not import-time.
        if self._sem is None:
            self._sem = asyncio.Semaphore(self._max_concurrent)
        return self._sem

    def path_for(self, chat_id: int, message_id: int) -> Path:
        return self._root / str(chat_id) / f"{message_id}.jpg"

    async def get_or_download(
        self, chat_id: int, message_id: int, download: Downloader
    ) -> Path | None:
        """Return the cached thumbnail path, downloading it once if missing.

        Concurrent callers for the same thumb join a single in-flight download
        (single-flight); awaiting is cancel-safe — a disconnecting caller does
        not abort the shared download for the others.
        """
        dest = self.path_for(chat_id, message_id)
        key = (chat_id, message_id)
        task = self._inflight.get(key)
        if task is None:
            if self._hit_and_touch(dest):
                return dest
            task = asyncio.ensure_future(self._download(dest, download))
            self._inflight[key] = task

            def _discard(_task: asyncio.Future[Path | None]) -> None:
                self._inflight.pop(key, None)

            task.add_done_callback(_discard)
        return await asyncio.shield(task)

    def _hit_and_touch(self, path: Path) -> bool:
        try:
            st = path.stat()
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        if self._max_bytes > 0 and time.time() - st.st_mtime >= self._touch_min_age:
            with contextlib.suppress(OSError):
                os.utime(path, None)
        return True

    async def _download(self, dest: Path, download: Downloader) -> Path | None:
        tmp = dest.with_name(f"{dest.name}.tmp.{uuid.uuid4().hex}")
        result: Path | None = None
        try:
            async with self._semaphore():
                if dest.exists():
                    return dest
                dest.parent.mkdir(parents=True, exist_ok=True)
                result = await download(tmp)
                if result is None:
                    return None
                written = Path(result)
                if not written.exists():
                    return None
                os.replace(written, dest)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            if result is not None:
                written = Path(result)
                if written not in {dest, tmp}:
                    with contextlib.suppress(OSError):
                        written.unlink(missing_ok=True)
        await self._maybe_sweep()
        return dest

    async def startup_sweep(self) -> None:
        """Evict on launch so a cache grown past the cap is trimmed at once."""
        if self._max_bytes > 0:
            await asyncio.to_thread(self._sweep)

    async def _maybe_sweep(self) -> None:
        self._writes_since_sweep += 1
        if self._max_bytes <= 0 or self._sweeping or self._writes_since_sweep < _SWEEP_EVERY:
            return
        self._writes_since_sweep = 0
        self._sweeping = True
        try:
            await asyncio.to_thread(self._sweep)
        finally:
            self._sweeping = False

    def _sweep(self) -> None:
        entries: list[tuple[float, int, Path]] = []
        total = 0
        for path in self._root.rglob("*.jpg"):
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, path))
            total += stat.st_size
        if total <= self._max_bytes:
            return
        target = int(self._max_bytes * _LOW_WATER)
        entries.sort()  # least-recently-used first
        for _mtime, size, path in entries:
            if total <= target:
                break
            try:
                path.unlink()
            except OSError:
                continue  # in use (e.g. being served) — skip, retry next sweep
            total -= size
        logger.debug("thumbnail cache swept to %d bytes (cap %d)", total, self._max_bytes)
