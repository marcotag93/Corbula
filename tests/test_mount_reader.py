"""Tests for the per-handle sequential reader and download throttle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator

import pytest

from corbula.mount.reader import DownloadThrottle, SequentialReader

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
    data = bytes(range(256)) * 32  # 8192 bytes
    stream = _FakeStream(data, chunk=1000)
    reader = SequentialReader(stream, DownloadThrottle())

    await reader.read(5000, 100)
    assert await reader.read(50, 10) == data[50:60]
    # First open aligns 5000 -> 4096; backward seek to 50 reopens at 0.
    assert stream.opens == [4096, 0]
    await reader.close()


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
