"""Per-open-file streaming reader with seek handling and a download throttle.

``MediaStream.chunks(offset)`` opens a *fresh* Telethon download each call, so a
naive ``read(offset, length)`` that reopened on every call would hammer Telegram
(and risk ``FloodWaitError``). :class:`SequentialReader` keeps one download alive
and serves contiguous reads from it, only reopening on a backward seek or a large
forward jump. Small forward gaps are consumed from the open stream.

:class:`DownloadThrottle` caps how many downloads run at once across all open
files — the primary guard against Explorer/indexer read storms.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from typing import Protocol

from .activity import note_read

_ALIGN = 4096  # iter_download requires 4096-aligned offsets
_MAX_FORWARD_SKIP = 1 << 20  # 1 MiB: discard small gaps, reopen for larger jumps


class _Stream(Protocol):
    size: int | None
    chunks: Callable[[int], AsyncGenerator[bytes, None]]


class DownloadThrottle:
    """Bound the number of concurrent Telegram downloads."""

    def __init__(self, limit: int = 2) -> None:
        self._limit = limit
        self._sem: asyncio.Semaphore | None = None

    def _semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self._limit)
        return self._sem

    async def acquire(self) -> None:
        await self._semaphore().acquire()

    def release(self) -> None:
        self._semaphore().release()


class SequentialReader:
    """Serve random-access reads of one media file over a single download."""

    def __init__(self, stream: _Stream, throttle: DownloadThrottle) -> None:
        self._stream = stream
        self._throttle = throttle
        self._gen: AsyncGenerator[bytes, None] | None = None
        self._pending = bytearray()  # bytes for [_pos, _gen_end), not yet returned
        self._pos = 0  # file offset of _pending[0]
        self._gen_end = 0  # file offset of the next byte the generator yields
        self._has_permit = False
        # WinFsp may issue overlapping reads on one handle; serialise them so the
        # single underlying async generator is never iterated/closed concurrently.
        self._lock = asyncio.Lock()

    async def _open(self, offset: int) -> None:
        await self._close()
        await self._throttle.acquire()
        self._has_permit = True
        self._gen = self._stream.chunks(offset)
        self._pending = bytearray()
        self._pos = offset
        self._gen_end = offset

    async def _close(self) -> None:
        if self._gen is not None:
            await self._gen.aclose()
            self._gen = None
        if self._has_permit:
            self._throttle.release()
            self._has_permit = False
        self._pending = bytearray()

    async def _pull_to(self, target_end: int) -> None:
        if self._gen is None:
            return
        while self._gen_end < target_end:
            try:
                chunk = await self._gen.__anext__()
            except StopAsyncIteration:
                break
            self._pending += chunk
            self._gen_end += len(chunk)

    async def read(self, offset: int, length: int) -> bytes:
        note_read()  # keep the session awake while the drive is actively read
        async with self._lock:
            return await self._read(offset, length)

    async def _read(self, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        size = self._stream.size
        if size is not None:
            if offset >= size:
                return b""
            length = min(length, size - offset)

        if self._gen is None or offset < self._pos or offset > self._gen_end + _MAX_FORWARD_SKIP:
            await self._open(offset - (offset % _ALIGN))

        # Skip forward to the requested offset, discarding any leading bytes.
        await self._pull_to(offset)
        drop = offset - self._pos
        if drop > 0:
            del self._pending[:drop]
            self._pos = offset

        await self._pull_to(offset + length)
        out = bytes(self._pending[:length])
        del self._pending[: len(out)]
        self._pos += len(out)
        return out

    async def close(self) -> None:
        async with self._lock:
            await self._close()
