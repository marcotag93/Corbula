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
import contextlib
import logging
import threading
import time
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Hashable
from itertools import count
from typing import Protocol

from .activity import note_read

logger = logging.getLogger(__name__)

_PART_SIZE = 1 << 20  # 1 MiB: matches Telegram's GetFile part boundary
_MAX_FORWARD_SKIP = 1 << 20  # 1 MiB: discard small gaps, reopen for larger jumps
_IDLE_TIMEOUT = 15.0  # release idle download streams so paused handles never starve others
_CONTENDED_IDLE_TIMEOUT = 2.0  # reclaim idle streams promptly when another reader is waiting
_DEFAULT_HANDLE_CACHE_PARTS = 8  # up to 8 MiB cached per file (header + tail hot together)
_DEFAULT_GLOBAL_CACHE_BYTES = 32 << 20  # 32 MiB shared cap across all open mount handles
_SHARED_CACHE_TTL = 120.0  # seconds before unreferenced shared parts expire from RAM
_OWNER_SEQ = count(1)


class _Stream(Protocol):
    size: int | None
    chunks: Callable[[int], AsyncGenerator[bytes, None]]


class _IdleEvictable(Protocol):
    def idle_duration(self, now: float) -> float | None: ...
    def contended_idle_limit(self, default_limit: float) -> float: ...
    async def evict_idle(self, default_limit: float) -> bool: ...


def _is_file_reference_expired(exc: BaseException) -> bool:
    return any(cls.__name__ == "FileReferenceExpiredError" for cls in type(exc).__mro__)


class DownloadThrottle:
    """Bound the number of concurrent Telegram downloads."""

    def __init__(
        self,
        limit: int = 2,
        *,
        contended_idle_timeout: float = _CONTENDED_IDLE_TIMEOUT,
    ) -> None:
        if limit <= 0:
            raise ValueError("limit must be positive")
        self._limit = limit
        self._contended_idle_timeout = max(0.0, contended_idle_timeout)
        self._available = limit
        self._waiters: deque[asyncio.Event] = deque()
        self._holders: set[_IdleEvictable] = set()

    def register_holder(self, holder: _IdleEvictable) -> None:
        self._holders.add(holder)

    def unregister_holder(self, holder: _IdleEvictable) -> None:
        self._holders.discard(holder)

    async def _reclaim_idle(self) -> bool:
        if self._contended_idle_timeout <= 0 or not self._holders:
            return False
        now = time.monotonic()
        best: tuple[float, _IdleEvictable] | None = None
        for holder in list(self._holders):
            idle = holder.idle_duration(now)
            if idle is None:
                continue
            limit = holder.contended_idle_limit(self._contended_idle_timeout)
            if idle >= limit and (best is None or idle > best[0]):
                best = (idle, holder)
        if best is None:
            return False
        return await best[1].evict_idle(self._contended_idle_timeout)

    def _next_reclaim_delay(self) -> float | None:
        if self._contended_idle_timeout <= 0 or not self._holders:
            return None
        now = time.monotonic()
        delay: float | None = None
        for holder in self._holders:
            limit = holder.contended_idle_limit(self._contended_idle_timeout)
            idle = holder.idle_duration(now)
            remaining = limit if idle is None else max(limit - idle, 0.001)
            if delay is None or remaining < delay:
                delay = remaining
        return delay

    async def acquire(self) -> None:
        while self._available <= 0:
            if await self._reclaim_idle() or self._available > 0:
                continue
            wait_for = self._next_reclaim_delay()
            event = asyncio.Event()
            self._waiters.append(event)
            try:
                if wait_for is None:
                    await event.wait()
                else:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(event.wait(), timeout=wait_for)
            finally:
                with contextlib.suppress(ValueError):
                    self._waiters.remove(event)
        self._available -= 1

    def release(self) -> None:
        if self._available < self._limit:
            self._available += 1
        for event in list(self._waiters):
            event.set()


class PartCache:
    """Bounded LRU cache of 1 MiB-aligned file parts shared across readers.

    Enforces a per-owner part limit, a global byte cap, and an optional TTL so
    shared file headers/trailers stay warm across handles without unbounded RAM.
    """

    def __init__(
        self,
        *,
        max_bytes: int = _DEFAULT_GLOBAL_CACHE_BYTES,
        max_parts_per_owner: int = _DEFAULT_HANDLE_CACHE_PARTS,
        ttl_seconds: float = 0.0,
    ) -> None:
        self._max_bytes = max(0, max_bytes)
        self._max_parts_per_owner = max(0, max_parts_per_owner)
        self._ttl_seconds = max(0.0, ttl_seconds)
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[Hashable, int], tuple[bytes, float]] = OrderedDict()
        self._owner_parts: dict[Hashable, OrderedDict[int, None]] = {}
        self._total_bytes = 0

    def _prune_expired_locked(self, now: float) -> None:
        if self._ttl_seconds <= 0:
            return
        while self._entries:
            (owner, part), (data, ts) = next(iter(self._entries.items()))
            if now - ts < self._ttl_seconds:
                break
            self._entries.popitem(last=False)
            self._total_bytes -= len(data)
            owner_map = self._owner_parts.get(owner)
            if owner_map is not None:
                owner_map.pop(part, None)
                if not owner_map:
                    del self._owner_parts[owner]

    @property
    def total_bytes(self) -> int:
        with self._lock:
            self._prune_expired_locked(time.monotonic())
            return self._total_bytes

    def has_owner(self, owner: Hashable) -> bool:
        with self._lock:
            self._prune_expired_locked(time.monotonic())
            return bool(self._owner_parts.get(owner))

    def get(self, owner: Hashable, part: int) -> bytes | None:
        key = (owner, part)
        with self._lock:
            now = time.monotonic()
            self._prune_expired_locked(now)
            item = self._entries.get(key)
            if item is None:
                return None
            data = item[0]
            self._entries[key] = (data, now)
            self._entries.move_to_end(key)
            owner_map = self._owner_parts.get(owner)
            if owner_map is not None:
                owner_map.move_to_end(part)
            return data

    def put(self, owner: Hashable, part: int, data: bytes) -> None:
        size = len(data)
        if (
            size == 0
            or self._max_bytes <= 0
            or self._max_parts_per_owner <= 0
            or size > self._max_bytes
        ):
            return
        key = (owner, part)
        with self._lock:
            now = time.monotonic()
            self._prune_expired_locked(now)
            existing = self._entries.get(key)
            owner_map = self._owner_parts.setdefault(owner, OrderedDict())
            if existing is not None:
                existing_data = existing[0]
                if len(existing_data) >= size:
                    self._entries[key] = (existing_data, now)
                    self._entries.move_to_end(key)
                    owner_map.move_to_end(part)
                    return
                self._total_bytes -= len(existing_data)
                self._entries[key] = (data, now)
                self._total_bytes += size
                self._entries.move_to_end(key)
                owner_map.move_to_end(part)
            else:
                self._entries[key] = (data, now)
                self._total_bytes += size
                owner_map[part] = None

            while len(owner_map) > self._max_parts_per_owner:
                evict_part, _ = owner_map.popitem(last=False)
                removed = self._entries.pop((owner, evict_part), None)
                if removed is not None:
                    self._total_bytes -= len(removed[0])

            while self._total_bytes > self._max_bytes and self._entries:
                (evict_owner, evict_part), removed = self._entries.popitem(last=False)
                self._total_bytes -= len(removed[0])
                evict_map = self._owner_parts.get(evict_owner)
                if evict_map is not None:
                    evict_map.pop(evict_part, None)
                    if not evict_map:
                        del self._owner_parts[evict_owner]

    def clear_owner(self, owner: Hashable) -> None:
        with self._lock:
            owner_map = self._owner_parts.pop(owner, None)
            if not owner_map:
                return
            for part in owner_map:
                removed = self._entries.pop((owner, part), None)
                if removed is not None:
                    self._total_bytes -= len(removed[0])

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._owner_parts.clear()
            self._total_bytes = 0


class SequentialReader:
    """Serve random-access reads of one media file over a single download."""

    def __init__(
        self,
        stream: _Stream | None,
        throttle: DownloadThrottle,
        *,
        idle_timeout: float = _IDLE_TIMEOUT,
        open_stream: Callable[[], Awaitable[_Stream | None]] | None = None,
        refresh_stream: Callable[[], Awaitable[_Stream | None]] | None = None,
        cache: PartCache | None = None,
        cache_key: Hashable | None = None,
        part_size: int = _PART_SIZE,
    ) -> None:
        if stream is None and open_stream is None:
            raise ValueError("SequentialReader requires stream or open_stream")
        if part_size <= 0:
            raise ValueError("part_size must be positive")
        self._stream: _Stream | None = stream
        self._open_stream = open_stream
        self._throttle = throttle
        self._idle_timeout = idle_timeout
        self._refresh_stream = refresh_stream
        self._part_size = part_size
        self._cache = (
            cache
            if cache is not None
            else PartCache(
                max_bytes=part_size * _DEFAULT_HANDLE_CACHE_PARTS,
                max_parts_per_owner=_DEFAULT_HANDLE_CACHE_PARTS,
            )
        )
        self._shared_cache = cache_key is not None
        self._cache_owner: Hashable = cache_key if cache_key is not None else next(_OWNER_SEQ)
        self._gen: AsyncGenerator[bytes, None] | None = None
        self._pending = bytearray()  # bytes for [_pos, _gen_end), not yet returned
        self._pos = 0  # file offset of _pending[0]
        self._gen_end = 0  # file offset of the next byte the generator yields
        self._part_idx = 0  # part index currently accumulating in _part_buf
        self._part_buf = bytearray()  # bytes for [_part_idx * _part_size, _gen_end)
        self._has_permit = False
        self._in_read = False
        self._last_activity = 0.0
        self._idle_handle: asyncio.TimerHandle | None = None
        self._reap_task: asyncio.Task[None] | None = None
        # WinFsp may issue overlapping reads on one handle; serialise them so the
        # single underlying async generator is never iterated/closed concurrently.
        self._lock = asyncio.Lock()

    def _has_live_resources(self) -> bool:
        if self._gen is not None or bool(self._part_buf):
            return True
        return not self._shared_cache and self._cache.has_owner(self._cache_owner)

    def _register_permit(self) -> None:
        self._has_permit = True
        register = getattr(self._throttle, "register_holder", None)
        if callable(register):
            register(self)

    def _release_permit(self) -> None:
        if not self._has_permit:
            return
        self._has_permit = False
        unregister = getattr(self._throttle, "unregister_holder", None)
        if callable(unregister):
            unregister(self)
        self._throttle.release()

    def idle_duration(self, now: float) -> float | None:
        if not self._has_permit or self._in_read or self._lock.locked():
            return None
        return max(0.0, now - self._last_activity)

    def contended_idle_limit(self, default_limit: float) -> float:
        if self._idle_timeout > 0:
            return min(default_limit, self._idle_timeout)
        return default_limit

    async def evict_idle(self, default_limit: float) -> bool:
        if not self._has_permit or self._in_read or self._lock.locked():
            return False
        async with self._lock:
            if not self._has_permit or self._in_read:
                return False
            idle = max(0.0, time.monotonic() - self._last_activity)
            if idle < self.contended_idle_limit(default_limit):
                return False
            self._flush_active_part()
            await self._close(clear_cache=False)
            return True

    def _cancel_idle_timer(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _arm_idle_timer(self, delay: float | None = None) -> None:
        self._cancel_idle_timer()
        if self._idle_timeout <= 0 or not self._has_live_resources():
            return
        wait = self._idle_timeout if delay is None else max(delay, 0.001)
        loop = asyncio.get_running_loop()
        self._idle_handle = loop.call_later(wait, self._schedule_reap)

    def _schedule_reap(self) -> None:
        self._idle_handle = None
        if not self._has_live_resources() or (
            self._reap_task is not None and not self._reap_task.done()
        ):
            return
        self._reap_task = asyncio.create_task(self._reap_if_idle())

    async def _reap_if_idle(self) -> None:
        try:
            async with self._lock:
                if not self._has_live_resources():
                    return
                remaining = self._idle_timeout - (time.monotonic() - self._last_activity)
                if remaining <= 0:
                    if self._shared_cache:
                        self._flush_active_part()
                    await self._close(clear_cache=not self._shared_cache)
                else:
                    self._arm_idle_timer(remaining)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("SequentialReader idle reap failed", exc_info=True)
        finally:
            self._reap_task = None

    def _flush_active_part(self) -> None:
        if self._part_buf:
            self._cache.put(self._cache_owner, self._part_idx, bytes(self._part_buf))
            self._part_buf = bytearray()

    def _record_chunk(self, chunk: bytes) -> None:
        total = len(chunk)
        if not self._part_buf and total == self._part_size and type(chunk) is bytes:
            self._cache.put(self._cache_owner, self._part_idx, chunk)
            self._part_idx += 1
            return
        view = memoryview(chunk)
        pos = 0
        while pos < total:
            if not self._part_buf and total - pos >= self._part_size:
                self._cache.put(
                    self._cache_owner,
                    self._part_idx,
                    bytes(view[pos : pos + self._part_size]),
                )
                self._part_idx += 1
                pos += self._part_size
                continue
            room = self._part_size - len(self._part_buf)
            take = min(room, total - pos)
            self._part_buf += view[pos : pos + take]
            pos += take
            if len(self._part_buf) == self._part_size:
                self._cache.put(self._cache_owner, self._part_idx, bytes(self._part_buf))
                self._part_idx += 1
                self._part_buf = bytearray()

    def _part_bytes(self, part_idx: int) -> bytearray | bytes | None:
        cached = self._cache.get(self._cache_owner, part_idx)
        if (
            self._part_buf
            and part_idx == self._part_idx
            and (cached is None or len(self._part_buf) > len(cached))
        ):
            return self._part_buf
        return cached

    def _read_cached_prefix(self, offset: int, length: int) -> bytes:
        chunks: list[bytes] = []
        cur = offset
        remaining = length
        while remaining > 0:
            part_idx = cur // self._part_size
            buf = self._part_bytes(part_idx)
            if buf is None:
                break
            part_start = part_idx * self._part_size
            rel_start = cur - part_start
            want_end = min(rel_start + remaining, self._part_size)
            if len(buf) >= want_end:
                chunks.append(bytes(buf[rel_start:want_end]))
                taken = want_end - rel_start
                cur += taken
                remaining -= taken
            else:
                buf_end = part_start + len(buf)
                if (
                    rel_start < len(buf)
                    and self._gen is not None
                    and self._pos <= buf_end <= self._gen_end + _MAX_FORWARD_SKIP
                ):
                    chunks.append(bytes(buf[rel_start:]))
                break
        if not chunks:
            return b""
        return chunks[0] if len(chunks) == 1 else b"".join(chunks)

    async def _ensure_stream(self) -> _Stream:
        if self._stream is not None:
            return self._stream
        if self._open_stream is None:
            raise FileNotFoundError("Stream source is unavailable")
        opened = await self._open_stream()
        if opened is None:
            raise FileNotFoundError("Media message is no longer available")
        self._stream = opened
        return opened

    async def _open(self, offset: int) -> None:
        stream = await self._ensure_stream()
        self._flush_active_part()
        # Keep an already-held permit across in-handle seeks so active playback
        # cannot be preempted by competing background handles mid-seek.
        await self._close(clear_cache=False, keep_permit=self._has_permit)
        if not self._has_permit:
            await self._throttle.acquire()
            self._register_permit()
        try:
            self._gen = stream.chunks(offset)
        except BaseException:
            self._release_permit()
            raise
        self._pending = bytearray()
        self._pos = offset
        self._gen_end = offset
        self._part_idx = offset // self._part_size
        self._part_buf = bytearray()

    async def _close(
        self,
        *,
        keep_pending: bool = False,
        clear_cache: bool = False,
        keep_permit: bool = False,
    ) -> None:
        self._cancel_idle_timer()
        gen, self._gen = self._gen, None
        if not keep_pending:
            self._pending = bytearray()
        self._part_buf = bytearray()
        if clear_cache:
            self._cache.clear_owner(self._cache_owner)
        close_failed = False
        try:
            if gen is not None:
                await gen.aclose()
        except BaseException:
            close_failed = True
            raise
        finally:
            if self._has_permit and (not keep_permit or close_failed):
                self._release_permit()

    async def _pull_to(self, target_end: int) -> None:
        if self._gen is None:
            return
        while self._gen_end < target_end:
            try:
                chunk = await self._gen.__anext__()
            except StopAsyncIteration:
                self._flush_active_part()
                await self._close(keep_pending=True, clear_cache=False)
                break
            except BaseException:
                await self._close(clear_cache=False)
                raise
            self._record_chunk(chunk)
            self._pending += chunk
            self._gen_end += len(chunk)

    async def read(self, offset: int, length: int) -> bytes:
        note_read()  # keep the session awake while the drive is actively read
        async with self._lock:
            self._cancel_idle_timer()
            self._in_read = True
            self._last_activity = time.monotonic()
            try:
                return await self._read_with_refresh(offset, length)
            finally:
                self._in_read = False
                self._last_activity = time.monotonic()
                if self._has_live_resources():
                    self._arm_idle_timer()

    async def _read_with_refresh(self, offset: int, length: int) -> bytes:
        try:
            return await self._read(offset, length)
        except Exception as exc:
            if not _is_file_reference_expired(exc) or self._refresh_stream is None:
                raise
            await self._close(clear_cache=False)
            refreshed = await self._refresh_stream()
            if refreshed is None:
                raise
            self._stream = refreshed
            return await self._read(offset, length)

    async def _read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length <= 0:
            return b""
        stream = await self._ensure_stream()
        size = stream.size
        if size is not None:
            if offset >= size:
                return b""
            length = min(length, size - offset)

        prefix = self._read_cached_prefix(offset, length)
        if len(prefix) == length:
            if (
                size is not None
                and self._gen is not None
                and offset + length >= size
                and self._gen_end >= size
            ):
                self._flush_active_part()
                await self._close(clear_cache=False)
            return prefix

        req_offset = offset + len(prefix)
        req_length = length - len(prefix)

        if (
            self._gen is None
            or req_offset < self._pos
            or req_offset > self._gen_end + _MAX_FORWARD_SKIP
        ):
            await self._open(req_offset - (req_offset % self._part_size))

        # Skip forward to the requested offset, discarding any leading bytes.
        await self._pull_to(req_offset)
        drop = min(req_offset - self._pos, len(self._pending))
        if drop > 0:
            del self._pending[:drop]
            self._pos += drop
        if self._pos < req_offset:
            return prefix

        await self._pull_to(req_offset + req_length)
        out = bytes(self._pending[:req_length])
        del self._pending[: len(out)]
        self._pos += len(out)
        if size is not None and self._pos >= size and self._gen is not None:
            self._flush_active_part()
            await self._close(clear_cache=False)
        return prefix + out if prefix else out

    def clear_cache(self) -> None:
        """Drop cached parts owned by this handle (thread-safe fallback)."""
        self._cache.clear_owner(self._cache_owner)

    async def close(self) -> None:
        self._cancel_idle_timer()
        task = self._reap_task
        if task is not None and not task.done():
            task.cancel()
        try:
            async with self._lock:
                if self._shared_cache:
                    self._flush_active_part()
                await self._close(clear_cache=not self._shared_cache)
        finally:
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
