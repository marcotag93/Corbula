"""Tests for the per-handle sequential reader and download throttle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator

import pytest

from corbula.mount.reader import DownloadThrottle, PartCache, SequentialReader

pytestmark = pytest.mark.asyncio


class _FakeStream:
    def __init__(self, data: bytes, chunk: int = 1000) -> None:
        self._data = data
        self._chunk = chunk
        self.size: int | None = len(data)
        self.opens: list[int] = []

    def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
        self.opens.append(offset)

        async def _gen() -> AsyncGenerator[bytes, None]:
            pos = offset
            while pos < len(self._data):
                yield self._data[pos : pos + self._chunk]
                pos += self._chunk

        return _gen()


async def test_sequential_reads_reuse_one_download() -> None:
    data = bytes(range(256)) * 8  # 2048 bytes
    stream = _FakeStream(data, chunk=512)
    reader = SequentialReader(stream, DownloadThrottle())

    assert await reader.read(0, 500) == data[0:500]
    assert await reader.read(500, 500) == data[500:1000]
    assert await reader.read(1000, 500) == data[1000:1500]
    assert stream.opens == [0]
    await reader.close()


async def test_small_forward_gap_keeps_stream() -> None:
    data = bytes(range(256)) * 8
    stream = _FakeStream(data, chunk=256)
    reader = SequentialReader(stream, DownloadThrottle())

    assert await reader.read(0, 100) == data[0:100]
    assert await reader.read(500, 100) == data[500:600]  # 400-byte gap, no reopen
    assert stream.opens == [0]
    await reader.close()


async def test_backward_seek_reopens_aligned() -> None:
    # Backward seek within the same 1 MiB part hits the in-RAM part buffer without reopening.
    data = bytes(range(256)) * 32  # 8192 bytes
    stream = _FakeStream(data, chunk=1000)
    reader = SequentialReader(stream, DownloadThrottle())

    await reader.read(5000, 100)
    assert await reader.read(50, 10) == data[50:60]
    assert stream.opens == [0]
    await reader.close()

    # Backward seek to an uncached earlier part reopens aligned to the part boundary.
    part_size = 4096
    big = bytes((i * 7) % 256 for i in range(part_size * 3))
    big_stream = _FakeStream(big, chunk=1024)
    big_reader = SequentialReader(big_stream, DownloadThrottle(), part_size=part_size)
    off = part_size * 2 + 500
    assert await big_reader.read(off, 100) == big[off : off + 100]
    assert await big_reader.read(50, 10) == big[50:60]
    assert big_stream.opens == [part_size * 2, 0]
    await big_reader.close()


async def test_large_forward_jump_reopens() -> None:
    data = bytes(2 << 21)  # 4 MiB
    stream = _FakeStream(data, chunk=512 * 1024)
    reader = SequentialReader(stream, DownloadThrottle())

    await reader.read(0, 10)
    target = 3 * 1024 * 1024
    await reader.read(target, 10)
    assert stream.opens == [0, target - (target % 4096)]
    await reader.close()


async def test_read_past_eof_returns_empty() -> None:
    data = b"abcdef"
    stream = _FakeStream(data, chunk=4)
    reader = SequentialReader(stream, DownloadThrottle())

    assert await reader.read(4, 100) == b"ef"  # clamped to file size
    assert await reader.read(100, 10) == b""
    await reader.close()


class _SlowStream:
    """A stream whose generator suspends mid-iteration, forcing interleaving."""

    def __init__(self, data: bytes, chunk: int = 256) -> None:
        self._data = data
        self._chunk = chunk
        self.size: int | None = len(data)

    def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
        async def _gen() -> AsyncGenerator[bytes, None]:
            pos = offset
            while pos < len(self._data):
                await asyncio.sleep(0)  # hand control to any other pending read
                yield self._data[pos : pos + self._chunk]
                pos += self._chunk

        return _gen()


async def test_concurrent_reads_do_not_race_the_generator() -> None:
    # WinFsp can issue overlapping reads on one handle; without the per-reader
    # lock this raised "asynchronous generator is already running".
    data = bytes(range(256)) * 8
    reader = SequentialReader(_SlowStream(data, chunk=256), DownloadThrottle())

    first, second = await asyncio.gather(reader.read(0, 500), reader.read(0, 500))
    assert first == data[0:500]
    assert second == data[0:500]
    await reader.close()


async def test_throttle_blocks_until_release() -> None:
    data = b"x" * 1000
    throttle = DownloadThrottle(limit=1)
    reader_a = SequentialReader(_FakeStream(data), throttle)
    reader_b = SequentialReader(_FakeStream(data), throttle)

    assert await reader_a.read(0, 10) == data[:10]
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(reader_b.read(0, 10), timeout=0.2)

    await reader_a.close()  # releases the only permit
    assert await reader_b.read(0, 10) == data[:10]
    await reader_b.close()


async def test_eof_releases_throttle_permit_immediately() -> None:
    data = b"abcdefghij"
    throttle = DownloadThrottle(limit=1)
    reader_a = SequentialReader(_FakeStream(data, chunk=5), throttle)
    reader_b = SequentialReader(_FakeStream(data, chunk=5), throttle)

    # Known-size EOF releases permit right away without needing close().
    assert await reader_a.read(0, len(data)) == data
    assert await asyncio.wait_for(reader_b.read(0, 4), timeout=0.2) == b"abcd"
    await reader_b.close()

    # Unknown-size StopAsyncIteration also releases permit while returning tail bytes.
    unknown = _FakeStream(data, chunk=4)
    unknown.size = None
    reader_c = SequentialReader(unknown, throttle)
    assert await reader_c.read(0, 100) == data
    assert await asyncio.wait_for(reader_b.read(0, 4), timeout=0.2) == b"abcd"
    await reader_a.close()
    await reader_b.close()
    await reader_c.close()


async def test_close_releases_permit_even_when_aclose_fails() -> None:
    class _BrokenCloseStream:
        size: int | None = 100

        def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
            async def _gen() -> AsyncGenerator[bytes, None]:
                try:
                    yield b"a" * 50
                    yield b"b" * 50
                finally:
                    raise RuntimeError("aclose boom")

            return _gen()

    throttle = DownloadThrottle(limit=1)
    reader_a = SequentialReader(_BrokenCloseStream(), throttle)
    reader_b = SequentialReader(_FakeStream(b"z" * 100), throttle)

    assert await reader_a.read(0, 10) == b"a" * 10
    with pytest.raises(RuntimeError, match="aclose boom"):
        await reader_a.close()

    # Permit must not have leaked.
    assert await asyncio.wait_for(reader_b.read(0, 10), timeout=0.2) == b"z" * 10
    await reader_b.close()


async def test_close_awaits_cancelled_reap_task_when_aclose_fails() -> None:
    class _BrokenCloseStream:
        size: int | None = 100

        def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
            async def _gen() -> AsyncGenerator[bytes, None]:
                try:
                    yield b"a" * 50
                    yield b"b" * 50
                finally:
                    raise RuntimeError("aclose boom")

            return _gen()

    reader = SequentialReader(_BrokenCloseStream(), DownloadThrottle(limit=1), idle_timeout=10.0)
    assert await reader.read(0, 10) == b"a" * 10
    reader._reap_task = asyncio.create_task(asyncio.sleep(10))
    task = reader._reap_task
    with pytest.raises(RuntimeError, match="aclose boom"):
        await reader.close()
    assert task.done()


async def test_pull_error_closes_stream_releases_permit_and_allows_reopen() -> None:
    data = b"0123456789" * 10

    class _FlakyStream:
        size: int | None = len(data)

        def __init__(self) -> None:
            self.calls = 0

        def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
            self.calls += 1
            fail = self.calls == 1

            async def _gen() -> AsyncGenerator[bytes, None]:
                yield data[offset : offset + 20]
                if fail:
                    raise ConnectionError("reset")
                yield data[offset + 20 :]

            return _gen()

    throttle = DownloadThrottle(limit=1)
    stream = _FlakyStream()
    reader = SequentialReader(stream, throttle)

    with pytest.raises(ConnectionError, match="reset"):
        await reader.read(0, 50)

    # Next read must reopen instead of returning silent EOF b"".
    assert await asyncio.wait_for(reader.read(0, 50), timeout=0.2) == data[:50]
    assert stream.calls == 2
    await reader.close()


async def test_early_eof_during_skip_clamps_pos_and_releases_permit() -> None:
    class _ShortStream:
        size: int | None = 1000

        def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
            async def _gen() -> AsyncGenerator[bytes, None]:
                if offset == 0:
                    yield b"x" * 100

            return _gen()

    throttle = DownloadThrottle(limit=1)
    reader = SequentialReader(_ShortStream(), throttle)
    assert await reader.read(500, 10) == b""
    assert reader._pos == 100
    assert reader._gen is None
    # Permit was released on early EOF.
    other = SequentialReader(_FakeStream(b"ok" * 10), throttle)
    assert await asyncio.wait_for(other.read(0, 2), timeout=0.2) == b"ok"
    await reader.close()
    await other.close()


async def test_idle_reaper_releases_permit_and_transparently_reopens() -> None:
    data = b"a" * 500 + b"b" * 500
    throttle = DownloadThrottle(limit=1)
    stream_a = _FakeStream(data, chunk=250)
    reader_a = SequentialReader(stream_a, throttle, idle_timeout=0.05)
    reader_b = SequentialReader(_FakeStream(data, chunk=250), throttle)

    assert await reader_a.read(0, 10) == b"a" * 10
    await asyncio.sleep(0.12)  # idle reaper closes reader_a's stream

    assert await asyncio.wait_for(reader_b.read(0, 10), timeout=0.2) == b"a" * 10
    await reader_b.close()

    # reader_a transparently reopens on next read.
    assert await reader_a.read(500, 10) == b"b" * 10
    assert len(stream_a.opens) == 2
    await reader_a.close()


async def test_file_reference_expired_refreshes_stream_once() -> None:
    class FileReferenceExpiredError(Exception):
        pass

    class _ExpiredStream:
        size: int | None = 100

        def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
            async def _gen() -> AsyncGenerator[bytes, None]:
                raise FileReferenceExpiredError("expired")
                yield b""  # pragma: no cover

            return _gen()

    fresh_data = b"fresh-payload" * 8
    refreshes = 0

    async def _refresh() -> _FakeStream:
        nonlocal refreshes
        refreshes += 1
        return _FakeStream(fresh_data)

    reader = SequentialReader(_ExpiredStream(), DownloadThrottle(limit=1), refresh_stream=_refresh)
    assert await reader.read(0, 13) == b"fresh-payload"
    assert refreshes == 1
    await reader.close()

    # If the refreshed stream also expires, error propagates without looping.
    async def _still_expired() -> _ExpiredStream:
        return _ExpiredStream()

    bad_reader = SequentialReader(
        _ExpiredStream(), DownloadThrottle(limit=1), refresh_stream=_still_expired
    )
    with pytest.raises(FileReferenceExpiredError):
        await bad_reader.read(0, 10)
    await bad_reader.close()


async def test_lazy_open_stream_defers_until_first_read_and_handles_missing() -> None:
    data = bytes(range(128)) * 4
    opens = 0

    async def _open() -> _FakeStream:
        nonlocal opens
        opens += 1
        await asyncio.sleep(0)
        return _FakeStream(data, chunk=128)

    with pytest.raises(ValueError, match="stream or open_stream"):
        SequentialReader(None, DownloadThrottle(limit=1))

    reader = SequentialReader(None, DownloadThrottle(limit=1), open_stream=_open)
    assert opens == 0  # not opened on construction

    # Concurrent first reads share one lazy open_stream() call.
    a, b = await asyncio.gather(reader.read(0, 64), reader.read(0, 64))
    assert a == data[:64] and b == data[:64]
    assert opens == 1
    await reader.close()

    async def _gone() -> None:
        return None

    missing_reader = SequentialReader(None, DownloadThrottle(limit=1), open_stream=_gone)
    with pytest.raises(FileNotFoundError):
        await missing_reader.read(0, 16)
    await missing_reader.close()


async def test_part_cache_header_trailer_header_avoids_reopen() -> None:
    # Real 1 MiB part size on a 3 MiB file: mimics MP4/MKV player open sequence.
    part = 1 << 20
    data = bytes((i // 4096) % 251 for i in range(part * 3))
    stream = _FakeStream(data, chunk=512 * 1024)
    cache = PartCache()
    reader = SequentialReader(stream, DownloadThrottle(limit=1), cache=cache)

    assert await reader.read(0, 64 * 1024) == data[: 64 * 1024]
    assert await reader.read(len(data) - 64 * 1024, 64 * 1024) == data[-64 * 1024 :]
    # Both header and trailer are now warm in RAM: no reopen or extra download.
    assert await reader.read(0, 128 * 1024) == data[: 128 * 1024]
    assert await reader.read(len(data) - 32 * 1024, 32 * 1024) == data[-32 * 1024 :]
    assert stream.opens == [0, 2 * part]
    assert cache.total_bytes > 0
    await reader.close()
    assert cache.total_bytes == 0


async def test_part_cache_hit_preserves_open_stream_and_skips_throttle() -> None:
    part = 4096
    data = bytes((i * 13) % 256 for i in range(part * 3))
    throttle = DownloadThrottle(limit=1)
    stream = _FakeStream(data, chunk=2048)
    reader = SequentialReader(stream, throttle, part_size=part)

    # Stream part 0 completely and move into part 1.
    assert await reader.read(0, part) == data[:part]
    assert await reader.read(part, 200) == data[part : part + 200]
    assert stream.opens == [0]

    # Out-of-order read back into part 0 hits RAM without closing the active stream.
    assert await reader.read(128, 64) == data[128:192]
    assert await reader.read(part + 200, 200) == data[part + 200 : part + 400]
    assert stream.opens == [0]
    await reader.close()

    # Cached hits also bypass DownloadThrottle when another reader holds the only permit.
    holder = SequentialReader(_FakeStream(b"h" * part, chunk=part), throttle, part_size=part)
    cached_stream = _FakeStream(data[:part], chunk=part)
    cached_reader = SequentialReader(cached_stream, throttle, part_size=part)
    assert await cached_reader.read(0, part) == data[:part]  # EOF releases permit, keeps cache
    assert await holder.read(0, 10) == b"h" * 10  # acquires the lone permit

    assert await asyncio.wait_for(cached_reader.read(100, 50), timeout=0.2) == data[100:150]
    assert cached_stream.opens == [0]
    await holder.close()
    await cached_reader.close()


async def test_straddling_read_uses_cached_leading_part_without_redownload() -> None:
    part = 1 << 20
    data = bytes((i // 4096) % 251 for i in range(part * 4))
    stream = _FakeStream(data, chunk=512 * 1024)
    reader = SequentialReader(stream, DownloadThrottle(limit=1))

    # Populate complete part 0, then jump past _MAX_FORWARD_SKIP to part 3.
    assert await reader.read(0, part) == data[:part]
    assert await reader.read(part * 3, 64) == data[part * 3 : part * 3 + 64]
    assert stream.opens == [0, part * 3]

    # Read straddling end of part 0 and start of part 1 must open at part 1, not 0.
    start = part - 64
    assert await reader.read(start, 128) == data[start : start + 128]
    assert stream.opens == [0, part * 3, part]
    await reader.close()


async def test_part_cache_lru_per_handle_and_global_bounds_and_cleanup() -> None:
    part = 1024
    # Per-handle cap = 2 parts, global cap = 3 parts across handles.
    cache = PartCache(max_bytes=part * 3, max_parts_per_owner=2)
    cache.put(1, 0, b"")  # empty ignored
    cache.put(1, 0, b"x" * (part * 4))  # oversize ignored
    assert cache.total_bytes == 0

    zero_cache = PartCache(max_bytes=0, max_parts_per_owner=2)
    zero_cache.put(1, 0, b"abc")
    assert zero_cache.total_bytes == 0

    # Putting a longer part upgrades a cached prefix; a shorter one never shrinks it.
    cache.put(1, 0, b"a" * 16)
    assert cache.total_bytes == 16
    cache.put(1, 0, b"a" * part)
    assert cache.total_bytes == part
    cache.put(1, 0, b"a" * 16)
    assert cache.get(1, 0) == b"a" * part
    cache.clear()

    data_a = bytes((i // part) % 250 for i in range(part * 4))
    data_b = bytes(((i // part) + 100) % 250 for i in range(part * 4))
    stream_a = _FakeStream(data_a, chunk=part)
    stream_b = _FakeStream(data_b, chunk=part)
    reader_a = SequentialReader(stream_a, DownloadThrottle(limit=2), cache=cache, part_size=part)
    reader_b = SequentialReader(stream_b, DownloadThrottle(limit=2), cache=cache, part_size=part)

    # reader_a caches parts 0 and 1, touches part 0 so part 1 is LRU, then loads part 2.
    assert await reader_a.read(0, part) == data_a[:part]
    assert await reader_a.read(part, part) == data_a[part : part * 2]
    assert await reader_a.read(0, 32) == data_a[:32]  # touch part 0 -> MRU
    assert await reader_a.read(part * 2, part) == data_a[part * 2 : part * 3]  # evicts part 1
    assert cache.total_bytes == part * 2
    assert await reader_a.read(0, 32) == data_a[:32]  # part 0 still hot
    assert stream_a.opens == [0]

    # reader_b caches parts 0 and 1 -> exceeds global 3-part cap, evicting oldest from reader_a.
    assert await reader_b.read(0, part) == data_b[:part]
    assert await reader_b.read(part, part) == data_b[part : part * 2]
    assert cache.total_bytes == part * 3

    # Closing reader_a drops only reader_a's entries; reader_b stays cached.
    await reader_a.close()
    assert cache.total_bytes == part * 2
    assert await reader_b.read(0, 16) == data_b[:16]
    assert stream_b.opens == [0]

    await reader_b.close()
    assert cache.total_bytes == 0


async def test_idle_reaper_clears_cached_parts_even_after_eof() -> None:
    part = 1024
    data = b"q" * part
    stream = _FakeStream(data, chunk=part)
    cache = PartCache(max_bytes=part * 4, max_parts_per_owner=4)
    reader = SequentialReader(
        stream, DownloadThrottle(limit=1), idle_timeout=0.05, cache=cache, part_size=part
    )

    assert await reader.read(0, part) == data  # EOF closes stream immediately, keeps cache
    assert reader._gen is None
    assert cache.total_bytes == part
    assert await reader.read(0, 16) == data[:16]  # hit before idle timeout
    assert stream.opens == [0]

    await asyncio.sleep(0.12)  # idle reaper frees cached parts
    assert cache.total_bytes == 0
    assert await reader.read(0, 16) == data[:16]  # transparently reopens
    assert stream.opens == [0, 0]
    await reader.close()


async def test_eof_via_cached_active_part_releases_throttle_permit() -> None:
    data = b"abcdefghij" * 100  # 1000 bytes
    throttle = DownloadThrottle(limit=1)
    reader_a = SequentialReader(_FakeStream(data, chunk=1000), throttle)
    reader_b = SequentialReader(_FakeStream(data, chunk=1000), throttle)

    # First small read pulls whole chunk into _part_buf while keeping stream open.
    assert await reader_a.read(0, 10) == data[:10]
    # Second read reaches EOF via _part_buf and must immediately release the permit.
    assert await reader_a.read(10, 990) == data[10:]
    assert reader_a._gen is None
    assert await asyncio.wait_for(reader_b.read(0, 10), timeout=0.2) == data[:10]
    await reader_a.close()
    await reader_b.close()


async def test_overlapping_read_bridges_active_partial_part_without_reopen() -> None:
    part = 1 << 20
    chunk = 512 * 1024
    data = bytes((i // 4096) % 251 for i in range(part * 3))
    stream = _FakeStream(data, chunk=chunk)
    reader = SequentialReader(stream, DownloadThrottle(limit=1), part_size=part)

    # First read pulls [0..512 KiB) into _part_buf with _gen parked at 512 KiB.
    assert await reader.read(0, 100 * 1024) == data[: 100 * 1024]
    # Overlapping backward read spanning 512 KiB must bridge _part_buf -> _gen without reopening.
    assert await reader.read(50 * 1024, 600 * 1024) == data[50 * 1024 : 650 * 1024]
    assert stream.opens == [0]

    # Advance into partial part 1 ([1 MiB..1.5 MiB) in _part_buf), then read across part 0 + 1.
    assert await reader.read(part, chunk) == data[part : part + chunk]
    assert await reader.read(0, part + chunk + 64 * 1024) == data[: part + chunk + 64 * 1024]
    assert stream.opens == [0]
    await reader.close()


async def test_record_chunk_handles_exact_and_multipart_chunks() -> None:
    part = 4096
    data = bytes((i * 19) % 256 for i in range(part * 3))
    cache = PartCache(max_bytes=part * 4, max_parts_per_owner=4)
    stream = _FakeStream(data, chunk=part * 2)
    reader = SequentialReader(stream, DownloadThrottle(limit=1), cache=cache, part_size=part)

    assert await reader.read(0, part * 3) == data
    assert cache.total_bytes == part * 3
    assert await reader.read(part, part) == data[part : part * 2]
    assert stream.opens == [0]
    reader.clear_cache()
    assert cache.total_bytes == 0
    await reader.close()


async def test_invalid_part_size_rejected() -> None:
    with pytest.raises(ValueError, match="part_size"):
        SequentialReader(_FakeStream(b"abc"), DownloadThrottle(), part_size=0)
    with pytest.raises(ValueError, match="limit"):
        DownloadThrottle(limit=0)


async def test_in_handle_seek_retains_throttle_permit_under_contention() -> None:
    part = 4096
    data = bytes((i * 17) % 256 for i in range(part * 3))
    throttle = DownloadThrottle(limit=1, contended_idle_timeout=5.0)
    stream_a = _FakeStream(data, chunk=1024)
    reader_a = SequentialReader(stream_a, throttle, part_size=part)
    reader_b = SequentialReader(_FakeStream(b"b" * part, chunk=part), throttle, part_size=part)

    assert await reader_a.read(part * 2, 64) == data[part * 2 : part * 2 + 64]
    waiter = asyncio.create_task(reader_b.read(0, 64))
    await asyncio.sleep(0.02)
    assert not waiter.done()

    # Backward seek inside reader_a reopens stream_a while keeping its permit ahead of reader_b.
    assert await asyncio.wait_for(reader_a.read(0, 64), timeout=0.2) == data[:64]
    assert stream_a.opens == [part * 2, 0]
    assert not waiter.done()

    await reader_a.close()
    assert await asyncio.wait_for(waiter, timeout=0.2) == b"b" * 64
    await reader_b.close()


async def test_contended_throttle_reclaims_idle_holder_quickly() -> None:
    part = 4096
    data_a = bytes((i * 5) % 256 for i in range(part * 2))
    data_b = bytes((i * 9) % 256 for i in range(part * 2))
    throttle = DownloadThrottle(limit=1, contended_idle_timeout=0.05)
    cache = PartCache()
    stream_a = _FakeStream(data_a, chunk=1024)
    reader_a = SequentialReader(
        stream_a, throttle, idle_timeout=15.0, cache=cache, cache_key=(10, 1), part_size=part
    )
    reader_b = SequentialReader(
        _FakeStream(data_b, chunk=1024),
        throttle,
        idle_timeout=15.0,
        cache=cache,
        cache_key=(10, 2),
        part_size=part,
    )

    # reader_a reads and goes idle; reader_b reclaims the permit within ~0.05s instead of 15s.
    assert await reader_a.read(0, 128) == data_a[:128]
    assert await asyncio.wait_for(reader_b.read(0, 128), timeout=0.5) == data_b[:128]
    assert reader_a._gen is None
    # Active partial part of reader_a was flushed to shared cache before eviction.
    assert await reader_a.read(0, 128) == data_a[:128]
    assert stream_a.opens == [0]

    await reader_a.close()
    await reader_b.close()


async def test_shared_part_cache_reuses_parts_across_handles_and_expires_by_ttl() -> None:
    part = 4096
    data = bytes((i * 23) % 256 for i in range(part * 3))
    cache = PartCache(max_bytes=part * 8, max_parts_per_owner=8, ttl_seconds=0.08)
    throttle = DownloadThrottle(limit=1)
    stream_1 = _FakeStream(data, chunk=2048)
    reader_1 = SequentialReader(stream_1, throttle, cache=cache, cache_key=(10, 1), part_size=part)

    assert await reader_1.read(0, 256) == data[:256]
    assert await reader_1.read(part * 2, 256) == data[part * 2 : part * 2 + 256]
    await reader_1.close()
    assert cache.total_bytes > 0

    # Second handle on the same immutable (chat_id, message_id) hits RAM with zero stream opens.
    stream_2 = _FakeStream(data, chunk=2048)
    reader_2 = SequentialReader(stream_2, throttle, cache=cache, cache_key=(10, 1), part_size=part)
    assert await reader_2.read(0, 256) == data[:256]
    assert await reader_2.read(part * 2, 256) == data[part * 2 : part * 2 + 256]
    assert stream_2.opens == []
    await reader_2.close()

    # Once TTL passes, shared entries expire cleanly and the next handle reopens.
    await asyncio.sleep(0.11)
    assert cache.total_bytes == 0
    stream_3 = _FakeStream(data, chunk=2048)
    reader_3 = SequentialReader(stream_3, throttle, cache=cache, cache_key=(10, 1), part_size=part)
    assert await reader_3.read(0, 64) == data[:64]
    assert stream_3.opens == [0]
    await reader_3.close()
