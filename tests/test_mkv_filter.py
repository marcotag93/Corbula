"""Streaming EBML filter: drops bulky pre-media elements, skips them at source."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable

import pytest

from corbula.services.mkv_filter import filter_mkv

_EBML = b"\x1a\x45\xdf\xa3"
_SEGMENT = b"\x18\x53\x80\x67"
_INFO = b"\x15\x49\xa9\x66"
_TRACKS = b"\x16\x54\xae\x6b"
_ATTACHMENTS = b"\x19\x41\xa4\x69"
_CLUSTER = b"\x1f\x43\xb6\x75"

ChunkFactory = Callable[[int], AsyncGenerator[bytes, None]]


def _vint(n: int) -> bytes:
    # 8-byte length descriptor: marker byte 0x01 then 7 bytes of value.
    return b"\x01" + n.to_bytes(7, "big")


def _el(element_id: bytes, payload: bytes) -> bytes:
    return element_id + _vint(len(payload)) + payload


def _make_factory(blob: bytes, counter: list[int]) -> ChunkFactory:
    def make_chunks(offset: int = 0) -> AsyncGenerator[bytes, None]:
        async def gen() -> AsyncGenerator[bytes, None]:
            pos = offset
            while pos < len(blob):
                chunk = blob[pos : pos + 4096]
                counter[0] += len(chunk)
                pos += len(chunk)
                yield chunk
                await asyncio.sleep(0)

        return gen()

    return make_chunks


async def _collect(make_chunks: ChunkFactory) -> bytes:
    out = bytearray()
    async for chunk in filter_mkv(make_chunks):
        out += chunk
    return bytes(out)


def _build_mkv(attachment_size: int) -> bytes:
    children = (
        _el(_INFO, b"\x44\x89\x84\x00\x00\x00\x00")
        + _el(_TRACKS, b"track-metadata")
        + _el(_ATTACHMENTS, b"\x00" * attachment_size)
        + _el(_CLUSTER, b"cluster-media-bytes")
    )
    return _el(_EBML, b"\x42\x86\x81\x01") + _el(_SEGMENT, children)


@pytest.mark.asyncio
async def test_drops_attachments_and_keeps_streams() -> None:
    blob = _build_mkv(attachment_size=4096)
    out = await _collect(_make_factory(blob, [0]))
    assert _ATTACHMENTS not in out
    assert _TRACKS in out
    assert b"track-metadata" in out
    assert b"cluster-media-bytes" in out
    # Segment length is rewritten to the 8-byte "unknown size" descriptor.
    assert _SEGMENT + b"\x01\xff\xff\xff\xff\xff\xff\xff" in out


@pytest.mark.asyncio
async def test_large_attachment_skipped_without_downloading() -> None:
    attachment = 3 * 1024 * 1024  # exceeds the re-open threshold
    blob = _build_mkv(attachment_size=attachment)
    counter = [0]
    out = await _collect(_make_factory(blob, counter))
    assert _ATTACHMENTS not in out
    assert b"cluster-media-bytes" in out
    # The attachment payload must never be pulled from the source.
    assert counter[0] < attachment


@pytest.mark.asyncio
async def test_non_mkv_passthrough_is_identical() -> None:
    blob = b"RIFF\x00\x01\x02\x03AVI LIST" + b"\xab" * 5000
    out = await _collect(_make_factory(blob, [0]))
    assert out == blob


@pytest.mark.asyncio
async def test_seek_to_jumps_past_earlier_clusters() -> None:
    children = (
        _el(_INFO, b"\x44\x89\x84\x00\x00\x00\x00")
        + _el(_TRACKS, b"track-metadata")
        + _el(_CLUSTER, b"first-cluster")
        + _el(_CLUSTER, b"second-cluster")
    )
    blob = _el(_EBML, b"\x42\x86\x81\x01") + _el(_SEGMENT, children)
    second = blob.index(_CLUSTER, blob.index(_CLUSTER) + 1)
    out = bytearray()
    async for chunk in filter_mkv(_make_factory(blob, [0]), seek_to=second):
        out += chunk
    assert b"track-metadata" in out  # header is still forwarded
    assert b"second-cluster" in out  # resumed at the requested offset
    assert b"first-cluster" not in out  # earlier clusters are skipped


@pytest.mark.asyncio
async def test_mkv_without_attachments_is_preserved() -> None:
    children = _el(_TRACKS, b"tk") + _el(_CLUSTER, b"media")
    blob = _el(_EBML, b"\x42\x86\x81\x01") + _el(_SEGMENT, children)
    out = await _collect(_make_factory(blob, [0]))
    assert b"tk" in out
    assert b"media" in out


@pytest.mark.asyncio
async def test_zero_leading_byte_and_truncated_vint_passthrough() -> None:
    from corbula.services.mkv_filter import _Reader

    # MP4 starts with 0x00 0x00 0x00 0x18 — must pass through byte-for-byte.
    mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x11" * 64
    assert await _collect(_make_factory(mp4, [0])) == mp4

    # Truncated VINT ID / size at EOF returns (None, b"") and preserves bytes.
    reader_zero = _Reader(_make_factory(b"\x00\x01", [0]))
    assert await reader_zero.read_id() == (None, b"")
    assert await reader_zero.read_size() == (None, b"")
    await reader_zero.close()

    truncated = b"\x1a\x45"  # 4-byte EBML ID truncated to 2 bytes
    assert await _collect(_make_factory(truncated, [0])) == truncated

    # Corrupt 0x00 byte inside Segment children falls back to passthrough.
    corrupt_children = _el(_TRACKS, b"tk") + b"\x00tail-bytes"
    blob = _el(_EBML, b"\x42\x86\x81\x01") + _el(_SEGMENT, corrupt_children)
    out = await _collect(_make_factory(blob, [0]))
    assert b"tk" in out
    assert b"\x00tail-bytes" in out


@pytest.mark.asyncio
async def test_unknown_and_huge_skip_sizes_fall_back_without_seeking() -> None:
    # Unknown-size Attachments (0x01ffffffffffffff = 72 PiB if decoded naively)
    # must never trigger a huge skip/reopen.
    unknown_vint = b"\x01\xff\xff\xff\xff\xff\xff\xff"
    bad_children = _el(_TRACKS, b"tk") + _ATTACHMENTS + unknown_vint + b"rest-payload"
    blob = _el(_EBML, b"\x42\x86\x81\x01") + _el(_SEGMENT, bad_children)
    opens: list[int] = []

    def make_chunks(offset: int = 0) -> AsyncGenerator[bytes, None]:
        opens.append(offset)

        async def _gen() -> AsyncGenerator[bytes, None]:
            yield blob[offset:]

        return _gen()

    out = await _collect(make_chunks)
    assert opens == [0]
    assert b"rest-payload" in out

    # Oversize (> _MAX_SKIP_BYTES) Attachments also falls back without seeking.
    huge_vint = _vint(10 * 1024**3)
    huge_children = _el(_TRACKS, b"tk") + _ATTACHMENTS + huge_vint + b"after-huge"
    blob2 = _el(_EBML, b"\x42\x86\x81\x01") + _el(_SEGMENT, huge_children)
    opens.clear()

    def make_chunks2(offset: int = 0) -> AsyncGenerator[bytes, None]:
        opens.append(offset)

        async def _gen() -> AsyncGenerator[bytes, None]:
            yield blob2[offset:]

        return _gen()

    out2 = await _collect(make_chunks2)
    assert opens == [0]
    assert b"after-huge" in out2


@pytest.mark.asyncio
async def test_seek_to_inside_cluster_header_preserves_cluster_header() -> None:
    children = _el(_TRACKS, b"tk") + _el(_CLUSTER, b"cluster-payload")
    blob = _el(_EBML, b"\x42\x86\x81\x01") + _el(_SEGMENT, children)
    cluster_start = blob.index(_CLUSTER)
    # seek_to lands inside the 12-byte Cluster ID + size header (cluster_start < seek_to <= pos).
    out = bytearray()
    async for chunk in filter_mkv(_make_factory(blob, [0]), seek_to=cluster_start + 2):
        out += chunk
    assert _CLUSTER in out
    assert b"cluster-payload" in out
