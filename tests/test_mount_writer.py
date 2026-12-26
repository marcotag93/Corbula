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


async def test_set_size_above_memory_threshold_rolls_over_to_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from corbula.mount import writer as writer_mod

    monkeypatch.setattr(writer_mod, "_SPOOL_MAX_MEMORY", 1024)
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="big.bin")

    writer.set_size(4096, allocation=False)
    assert writer._spool._rolled is True
    assert writer.size == 4096

    await writer.finalize()
    assert uploader.calls == [(1, b"\x00" * 4096, "big.bin", 4096)]


async def test_set_size_validation_and_allocation_shrink() -> None:
    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="a.bin")

    with pytest.raises(ValueError, match="non-negative"):
        writer.set_size(-1, allocation=False)
    with pytest.raises(ValueError, match="non-negative"):
        writer.write(b"x", offset=-1, write_to_end_of_file=False)

    writer.write(b"0123456789", offset=0, write_to_end_of_file=False)
    writer.set_size(20, allocation=True)
    assert writer.size == 10
    writer.set_size(12, allocation=True)  # shrinks unused padding, keeps logical size
    assert writer.size == 10
    writer.set_size(4, allocation=True)  # shrinks below logical size
    assert writer.size == 4

    await writer.finalize()
    assert uploader.calls == [(1, b"0123", "a.bin", 4)]


async def test_prewrite_caps_reject_oversize_and_over_quota() -> None:
    from corbula.services.upload_service import FileTooLargeError, StorageLimitExceededError

    uploader = _FakeUploader()
    w_size = SpoolWriter(uploader, folder_id=1, file_name="a.bin", max_file_size=10)
    with pytest.raises(FileTooLargeError):
        w_size.set_size(11, allocation=False)
    with pytest.raises(FileTooLargeError):
        w_size.write(b"x" * 11, offset=0, write_to_end_of_file=False)
    w_size.discard()

    w_quota = SpoolWriter(
        uploader,
        folder_id=1,
        file_name="b.bin",
        storage_limit_bytes=100,
        storage_used_bytes=95,
    )
    with pytest.raises(StorageLimitExceededError):
        w_quota.set_size(6, allocation=False)
    with pytest.raises(StorageLimitExceededError):
        w_quota.write(b"123456", offset=0, write_to_end_of_file=False)
    assert w_quota.write(b"12345", offset=0, write_to_end_of_file=False) == 5
    await w_quota.finalize()
    assert uploader.calls == [(1, b"12345", "b.bin", 5)]


async def test_concurrent_writes_are_thread_safe() -> None:
    import threading

    uploader = _FakeUploader()
    writer = SpoolWriter(uploader, folder_id=1, file_name="parallel.bin")
    errors: list[BaseException] = []

    def _worker(chunk_idx: int) -> None:
        try:
            payload = bytes([chunk_idx]) * 1024
            writer.write(payload, offset=chunk_idx * 1024, write_to_end_of_file=False)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    await writer.finalize()
    expected = b"".join(bytes([i]) * 1024 for i in range(8))
    assert uploader.calls == [(1, expected, "parallel.bin", len(expected))]


async def test_finalize_marks_active_upload_and_tolerates_concurrent_discard() -> None:
    import asyncio

    from corbula.mount import activity

    activity._last_read = 0.0
    activity._last_write = 0.0
    activity._active_uploads = 0
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowUploader:
        async def upload_to_folder(
            self, folder_id: int, stream: BinaryIO, file_name: str, size: int
        ) -> object:
            started.set()
            await release.wait()
            assert stream.read() == b"data"
            return object()

    writer = SpoolWriter(_SlowUploader(), folder_id=1, file_name="slow.bin")
    writer.write(b"data", offset=0, write_to_end_of_file=False)
    activity._last_write = 0.0  # simulate long upload past normal write window

    task = asyncio.create_task(writer.finalize())
    await started.wait()
    assert activity.was_active_within(30.0) is True
    writer.discard()  # must not close spool while upload_to_folder is reading it
    release.set()
    await task
    assert activity._active_uploads == 0
    assert activity.active_upload_count() == 0


async def test_finalize_tags_real_upload_service_as_mount_source(db: object) -> None:
    from corbula.db.session import Database
    from corbula.services.folder_service import FolderService
    from corbula.services.storage_service import StorageUsageView
    from corbula.services.upload_service import UploadService, UploadStatus

    assert isinstance(db, Database)
    folders = FolderService(db=db)
    folder = await folders.create_folder("DriveUploads")
    await folders.set_upload_channel(folder.id, 1234)

    class _Writer:
        async def max_upload_size(self, refresh: bool = False) -> int:
            return 1024

        async def upload_file(
            self, chat_id: int, stream: BinaryIO, file_name: str, progress: object | None = None
        ) -> int:
            assert progress is not None
            return 555

    class _Reader:
        async def is_allowed_chat(self, chat_id: int) -> bool:
            return True

    class _Storage:
        def invalidate(self) -> None:
            return None

        async def usage(self) -> StorageUsageView:
            return StorageUsageView(
                used_bytes=0, limit_bytes=0, free_bytes=None, low=False, over=False
            )

    service = UploadService(
        writer=_Writer(),  # type: ignore[arg-type]
        folders=folders,
        storage=_Storage(),  # type: ignore[arg-type]
        reader=_Reader(),  # type: ignore[arg-type]
    )
    writer = SpoolWriter(service, folder_id=folder.id, file_name="mount-file.txt")
    writer.write(b"abc", offset=0, write_to_end_of_file=False)
    await writer.finalize()

    jobs = service.list_jobs()
    assert len(jobs) == 1
    assert jobs[0].source == "mount"
    assert jobs[0].file_name == "mount-file.txt"
    assert jobs[0].status is UploadStatus.DONE
