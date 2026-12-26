"""Streaming Matroska/WebM filter that drops bulky non-essential header data.

Some mkv files place a large ``Attachments`` element (cover art, fonts) — or
``Cues``/``Chapters``/``Tags`` — *before* the first media ``Cluster``. Streamed
linearly over a slow link this stalls playback: ffmpeg (and players) must read
through tens of MB of attachments before the first video frame.

``filter_mkv`` walks the top-level EBML structure on the fly and forwards only
what playback needs (EBML header, Segment, Info, Tracks, then every Cluster).
Skippable elements are dropped; large ones are skipped by **re-opening the
source download past them** (via ``make_chunks(offset)``), so their bytes are
never fetched from Telegram. The Segment length is rewritten to "unknown" so the
shortened stream is still valid.

The filter is best-effort: anything that does not look like mkv is passed
through untouched.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator, Callable

ChunkFactory = Callable[[int], AsyncGenerator[bytes, None]]

_EBML_ID = 0x1A45DFA3
_SEGMENT_ID = 0x18538067
_CLUSTER_ID = 0x1F43B675
_SEEK_HEAD_ID = 0x114D9B74

# Bulky, non-essential top-level Segment children that precede the media.
_SKIP_IDS = frozenset(
    (
        0x1941A469,  # Attachments
        0x1C53BB6B,  # Cues
        0x1043A770,  # Chapters
        0x1254C367,  # Tags
        _SEEK_HEAD_ID,  # SeekHead (offsets become stale once we rewrite the stream)
    )
)

_ALIGN = 4096  # Telegram GetFile offsets must be 4 KiB-aligned.
_SEEK_SKIP_THRESHOLD = 1 << 20  # only re-open the download for skips bigger than this
_MAX_SKIP_BYTES = 1 << 30  # never seek past a corrupt/impossible element size (> 1 GiB)
_UNKNOWN_SIZE = b"\x01\xff\xff\xff\xff\xff\xff\xff"  # 8-byte "unknown length" VINT
_MAX_ID_LEN = 4  # EBML element IDs are 1 to 4 bytes
_MAX_SIZE_LEN = 8  # EBML size descriptors are 1 to 8 bytes
_COPY_CHUNK = 1 << 16


class _Reader:
    """Sequential reader over ``make_chunks`` with absolute-offset skipping."""

    def __init__(self, make_chunks: ChunkFactory) -> None:
        self._make = make_chunks
        self._gen = make_chunks(0)
        self._buf = bytearray()
        self._pos = 0
        self._eof = False

    async def _pull(self) -> bool:
        try:
            chunk = await self._gen.__anext__()
        except StopAsyncIteration:
            self._eof = True
            return False
        self._buf += chunk
        return True

    async def read(self, n: int) -> bytes:
        while len(self._buf) < n and not self._eof:
            await self._pull()
        data = bytes(self._buf[:n])
        del self._buf[:n]
        self._pos += len(data)
        return data

    def _unread(self, data: bytes) -> None:
        if data:
            self._buf[:0] = data
            self._pos -= len(data)

    async def read_id(self) -> tuple[int | None, bytes]:
        first = await self.read(1)
        if not first:
            return None, b""
        mask = 0x80
        length = 1
        while length <= _MAX_ID_LEN and not (first[0] & mask):
            mask >>= 1
            length += 1
        if length > _MAX_ID_LEN:
            self._unread(first)
            return None, b""
        rest = await self.read(length - 1)
        raw = first + rest
        if len(rest) < length - 1:
            self._unread(raw)
            return None, b""
        return int.from_bytes(raw, "big"), raw

    async def read_size(self) -> tuple[int | None, bytes]:
        first = await self.read(1)
        if not first:
            return None, b""
        mask = 0x80
        length = 1
        while length <= _MAX_SIZE_LEN and not (first[0] & mask):
            mask >>= 1
            length += 1
        if length > _MAX_SIZE_LEN:
            self._unread(first)
            return None, b""
        rest = await self.read(length - 1)
        raw = first + rest
        if len(rest) < length - 1:
            self._unread(raw)
            return None, b""
        value = first[0] & (mask - 1)
        for b in rest:
            value = (value << 8) | b
        if value == (1 << (7 * length)) - 1:
            return None, raw
        return value, raw

    async def skip(self, n: int) -> None:
        if n <= 0:
            return
        if n <= _SEEK_SKIP_THRESHOLD:
            remaining = n
            while remaining > 0:
                data = await self.read(min(remaining, _COPY_CHUNK))
                if not data:
                    break
                remaining -= len(data)
            return
        target = self._pos + n
        await self._gen.aclose()
        aligned = target - (target % _ALIGN)
        self._gen = self._make(aligned)
        self._buf.clear()
        self._eof = False
        self._pos = aligned
        await self.read(target - aligned)

    async def drain(self) -> AsyncGenerator[bytes, None]:
        if self._buf:
            yield bytes(self._buf)
            self._pos += len(self._buf)
            self._buf.clear()
        while not self._eof:
            await self._pull()
            if self._buf:
                yield bytes(self._buf)
                self._pos += len(self._buf)
                self._buf.clear()

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self._gen.aclose()


async def _forward_element(
    reader: _Reader, id_raw: bytes, size: int, size_raw: bytes
) -> AsyncGenerator[bytes, None]:
    yield id_raw + size_raw
    remaining = size
    while remaining > 0:
        data = await reader.read(min(remaining, _COPY_CHUNK))
        if not data:
            break
        remaining -= len(data)
        yield data


async def _passthrough(reader: _Reader, prefix: bytes = b"") -> AsyncGenerator[bytes, None]:
    if prefix:
        yield prefix
    async for chunk in reader.drain():
        yield chunk


async def _finish_at_cluster(
    reader: _Reader, header: bytes, seek_to: int | None
) -> AsyncGenerator[bytes, None]:
    if seek_to is not None and seek_to > reader._pos:
        # Resume mid-file: jump to the requested byte offset and forward
        # the rest. ffmpeg's Matroska demuxer resyncs to the next cluster,
        # so we needn't land exactly on a cluster boundary.
        await reader.skip(seek_to - reader._pos)
        async for chunk in _passthrough(reader):
            yield chunk
        return
    # Media starts here — forward this cluster and everything after.
    async for chunk in _passthrough(reader, header):
        yield chunk


async def _filter_children(
    reader: _Reader, seek_to: int | None = None
) -> AsyncGenerator[bytes, None]:
    """Forward Segment children, dropping skippable elements, until the media."""
    while True:
        cid, cid_raw = await reader.read_id()
        if cid is None:
            async for chunk in _passthrough(reader):
                yield chunk
            return
        csize, csize_raw = await reader.read_size()
        if csize is None and not csize_raw:
            async for chunk in _passthrough(reader, cid_raw):
                yield chunk
            return
        if cid == _CLUSTER_ID:
            async for chunk in _finish_at_cluster(reader, cid_raw + csize_raw, seek_to):
                yield chunk
            return
        if csize is None or (cid in _SKIP_IDS and csize > _MAX_SKIP_BYTES):
            async for chunk in _passthrough(reader, cid_raw + csize_raw):
                yield chunk
            return
        if cid in _SKIP_IDS:
            await reader.skip(csize)
            continue
        async for chunk in _forward_element(reader, cid_raw, csize, csize_raw):
            yield chunk


async def filter_mkv(
    make_chunks: ChunkFactory, seek_to: int | None = None
) -> AsyncGenerator[bytes, None]:
    reader = _Reader(make_chunks)
    try:
        ebml_id, ebml_raw = await reader.read_id()
        if ebml_id != _EBML_ID:
            # Not mkv — pass the whole stream through untouched.
            async for chunk in _passthrough(reader, ebml_raw):
                yield chunk
            return

        ebml_size, ebml_size_raw = await reader.read_size()
        if ebml_size is None:
            async for chunk in _passthrough(reader, ebml_raw + ebml_size_raw):
                yield chunk
            return
        async for chunk in _forward_element(reader, ebml_raw, ebml_size, ebml_size_raw):
            yield chunk

        seg_id, seg_raw = await reader.read_id()
        if seg_id != _SEGMENT_ID:
            async for chunk in _passthrough(reader, seg_raw):
                yield chunk
            return
        seg_size, seg_size_raw = await reader.read_size()
        if seg_size is None and not seg_size_raw:
            async for chunk in _passthrough(reader, seg_raw):
                yield chunk
            return
        yield seg_raw + _UNKNOWN_SIZE

        async for chunk in _filter_children(reader, seek_to):
            yield chunk
    finally:
        await reader.close()
