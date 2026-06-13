"""Tests for the mount spool-and-upload write path."""

from __future__ import annotations

from typing import BinaryIO

import pytest

from corbula.mount.writer import SpoolWriter

pytestmark = pytest.mark.asyncio


class _FakeUploader:
    def __init__(self) -> None:
        self.calls: list[tuple[int, bytes, str, int]] = []

    async def upload_to_folder(
        self, folder_id: int, stream: BinaryIO, file_name: str, size: int
    ) -> object:
        self.calls.append((folder_id, stream.read(), file_name, size))
        return object()


async def test_sequential_writes_upload_once_on_finalize() -> None:
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=7, file_name="clip.bin")

    writer.write(b"hello ", offset=0, write_to_end_of_file=False)
    writer.write(b"world", offset=6, write_to_end_of_file=False)
    assert writer.size == 11

    await writer.finalize()

    assert uploader.calls == [(7, b"hello world", "clip.bin", 11)]


async def test_write_to_end_of_file_appends() -> None:
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="a.txt")

    writer.write(b"ab", offset=0, write_to_end_of_file=False)
    writer.write(b"cd", offset=0, write_to_end_of_file=True)

    await writer.finalize()
    assert uploader.calls[0][1] == b"abcd"


async def test_constrained_write_past_eof_is_dropped() -> None:
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="a.txt")

    assert writer.write(b"xx", offset=100, write_to_end_of_file=False, constrained_io=True) == 0
    assert writer.size == 0
    writer.discard()


async def test_set_size_then_constrained_writes_land() -> None:
    # Explorer's cached copy: set the file size up front, then fill it with
    # constrained writes. Without set_size the spool would stay empty.
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=3, file_name="copy.bin")

    writer.set_size(11, allocation=False)
    assert writer.write(b"hello ", offset=0, write_to_end_of_file=False, constrained_io=True) == 6
    assert writer.write(b"world", offset=6, write_to_end_of_file=False, constrained_io=True) == 5

    await writer.finalize()
    assert uploader.calls == [(3, b"hello world", "copy.bin", 11)]


async def test_constrained_write_clamps_to_logical_size() -> None:
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="a.bin")

    writer.set_size(4, allocation=False)
    # Write straddling EOF is clamped to the logical size.
    assert writer.write(b"abcdef", offset=2, write_to_end_of_file=False, constrained_io=True) == 2

    await writer.finalize()
    assert uploader.calls[0][1] == b"\x00\x00ab"


async def test_allocation_padding_is_stripped_on_finalize() -> None:
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="a.bin")

    writer.set_size(4096, allocation=True)  # capacity hint rounds up
    writer.write(b"hi", offset=0, write_to_end_of_file=False)
    assert writer.size == 2

    await writer.finalize()
    assert uploader.calls[0][1] == b"hi"  # no trailing zero padding uploaded


async def test_truncate_resets_buffer() -> None:
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="a.txt")

    writer.write(b"stale", offset=0, write_to_end_of_file=False)
    writer.truncate()
    writer.write(b"fresh", offset=0, write_to_end_of_file=False)

    await writer.finalize()
    assert uploader.calls[0][1] == b"fresh"


async def test_finalize_is_idempotent() -> None:
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="a.txt")
    writer.write(b"x", offset=0, write_to_end_of_file=False)

    await writer.finalize()
    await writer.finalize()

    assert len(uploader.calls) == 1


async def test_discard_skips_upload() -> None:
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="a.txt")
    writer.write(b"x", offset=0, write_to_end_of_file=False)

    writer.discard()

    assert uploader.calls == []
