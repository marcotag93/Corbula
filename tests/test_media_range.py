"""Range parsing and byte-trimming for the /media streaming endpoint."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

import pytest

from corbula.api.v1 import media
from corbula.api.v1.media import (
    _cancel_producers,
    _client_aware_stream,
    _parse_range,
    _ranged,
    reset_streams,
    streams_active,
)


async def _gen(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def test_parse_range_open_ended() -> None:
    assert _parse_range("bytes=0-", 1000) == (0, 999)


def test_parse_range_explicit() -> None:
    assert _parse_range("bytes=200-499", 1000) == (200, 499)


def test_parse_range_suffix() -> None:
    assert _parse_range("bytes=-100", 1000) == (900, 999)


def test_parse_range_clamps_end() -> None:
    assert _parse_range("bytes=500-100000", 1000) == (500, 999)


@pytest.mark.parametrize(
    "header",
    [None, "", "bytes=abc", "bytes=2000-3000", "bytes=600-500", "bytes=-0"],
)
def test_parse_range_rejects(header: str | None) -> None:
    assert _parse_range(header, 1000) is None


def test_parse_range_unknown_size() -> None:
    assert _parse_range("bytes=0-", None) is None


@pytest.mark.asyncio
async def test_ranged_skips_and_limits() -> None:
    # Source yields 0..29 across 3 chunks; request bytes 5..14 (skip=5, len=10).
    source = _gen([bytes(range(10)), bytes(range(10, 20)), bytes(range(20, 30))])
    out = b"".join([c async for c in _ranged(source, skip=5, length=10)])
    assert out == bytes(range(5, 15))


@pytest.mark.asyncio
async def test_ranged_stops_early_and_closes() -> None:
    closed = False

    async def src() -> AsyncIterator[bytes]:
        nonlocal closed
        try:
            for _ in range(1000):
                yield b"\x00" * 4
        finally:
            closed = True

    out = b"".join([c async for c in _ranged(src(), skip=0, length=6)])
    assert out == b"\x00" * 6
    assert closed is True


@pytest.mark.asyncio
async def test_client_aware_stream_passes_through_and_closes() -> None:
    closed = False

    async def src() -> AsyncIterator[bytes]:
        nonlocal closed
        try:
            for i in range(3):
                yield bytes([i])
        finally:
            closed = True

    out = [c async for c in _client_aware_stream(src())]
    assert out == [b"\x00", b"\x01", b"\x02"]
    assert closed is True


@pytest.mark.asyncio
async def test_client_aware_stream_reraises_source_error() -> None:
    # A source that dies mid-stream must abort the response (so the real error
    # surfaces) rather than end short and trip uvicorn's Content-Length check.
    async def src() -> AsyncIterator[bytes]:
        yield b"a"
        raise RuntimeError("download died")

    received: list[bytes] = []
    with pytest.raises(RuntimeError, match="download died"):
        async for chunk in _client_aware_stream(src()):
            received.append(chunk)
    assert received == [b"a"]  # buffered bytes still delivered before the abort


@pytest.mark.asyncio
async def test_client_aware_stream_aborts_when_source_ends_short() -> None:
    # A source that ends cleanly but short of the declared length must abort,
    # not finalise a body that under-runs Content-Length.
    async def src() -> AsyncIterator[bytes]:
        yield b"ab"
        yield b"cd"

    received: list[bytes] = []
    with pytest.raises(RuntimeError, match="ended early"):
        async for chunk in _client_aware_stream(src(), expected=10):
            received.append(chunk)
    assert received == [b"ab", b"cd"]


@pytest.mark.asyncio
async def test_client_aware_stream_full_length_completes() -> None:
    async def src() -> AsyncIterator[bytes]:
        yield b"ab"
        yield b"cd"

    out = [c async for c in _client_aware_stream(src(), expected=4)]
    assert out == [b"ab", b"cd"]


@pytest.mark.asyncio
async def test_client_aware_stream_aborts_and_closes_on_reset() -> None:
    media._active_producers.clear()
    closed = asyncio.Event()

    async def src() -> AsyncIterator[bytes]:
        try:
            while True:
                yield b"x"
                await asyncio.sleep(0.01)
        finally:
            closed.set()

    stream = _client_aware_stream(src())
    assert await stream.__anext__() == b"x"  # one chunk delivered, producer live

    await reset_streams()  # server-side teardown (viewer close / VLC handoff)

    # The body must raise rather than end short under a declared Content-Length.
    with pytest.raises(asyncio.CancelledError):
        async for _chunk in stream:
            pass
    await asyncio.wait_for(closed.wait(), timeout=1)  # source closed, not leaked


def test_streams_active_idle_when_no_producers_and_no_recent_delivery() -> None:
    media._active_producers.clear()
    media._last_chunk_at = 0.0
    assert streams_active() is False


def test_streams_active_counts_open_producer() -> None:
    # An open producer (a live connection, e.g. a back-pressured in-app stream)
    # counts as active even with no recent delivery.
    media._active_producers.clear()
    media._last_chunk_at = 0.0

    async def forever() -> None:
        await asyncio.sleep(100)

    async def run() -> None:
        task = asyncio.create_task(forever())
        media._active_producers.add(task)
        task.add_done_callback(media._active_producers.discard)
        try:
            assert streams_active() is True
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())


def test_streams_active_counts_recent_delivery_without_producer() -> None:
    # VLC pulls a burst then closes the connection (no producer) but is still
    # playing/refilling — recent delivery within the window keeps it active.
    media._active_producers.clear()
    media._last_chunk_at = time.monotonic()
    assert streams_active() is True


def test_streams_active_expires_after_window() -> None:
    media._active_producers.clear()
    media._last_chunk_at = time.monotonic() - media._STREAM_ACTIVE_WINDOW - 1
    assert streams_active() is False


@pytest.mark.asyncio
async def test_client_aware_stream_stamps_delivery() -> None:
    media._active_producers.clear()
    media._last_chunk_at = 0.0

    async def src() -> AsyncIterator[bytes]:
        yield b"x"
        await asyncio.sleep(100)

    stream = _client_aware_stream(src())
    assert await stream.__anext__() == b"x"
    assert media._last_chunk_at > 0.0  # delivery stamped the activity clock

    await reset_streams()
    with pytest.raises(asyncio.CancelledError):
        async for _chunk in stream:
            pass


@pytest.mark.asyncio
async def test_cancel_producers_runs_cleanup() -> None:
    cleaned = False
    started = asyncio.Event()

    async def runner() -> None:
        nonlocal cleaned
        try:
            started.set()
            await asyncio.sleep(100)
        finally:
            cleaned = True

    task = asyncio.create_task(runner())
    await started.wait()
    await _cancel_producers([task])
    assert task.done()
    assert cleaned is True  # the producer's finally ran (download released)


@pytest.mark.asyncio
async def test_reset_streams_spares_later_streams() -> None:
    media._active_producers.clear()

    async def forever() -> None:
        await asyncio.sleep(100)

    active = asyncio.create_task(forever())
    media._active_producers.add(active)
    active.add_done_callback(media._active_producers.discard)

    await reset_streams()
    assert active.cancelled()

    # reset_streams must not wipe the registry — a stream opened afterwards
    # (e.g. VLC's own) stays tracked and untouched by that call.
    later = asyncio.create_task(forever())
    media._active_producers.add(later)
    later.add_done_callback(media._active_producers.discard)
    await asyncio.sleep(0)
    assert not later.cancelled()
    assert later in media._active_producers

    later.cancel()
    with pytest.raises(asyncio.CancelledError):
        await later
