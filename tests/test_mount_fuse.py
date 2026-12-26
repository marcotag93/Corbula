"""FuseOperations tests over in-memory fakes (no libfuse, no Telethon, no DB)."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import AsyncGenerator
from io import IOBase
from types import SimpleNamespace
from typing import Any

import pytest

from corbula.mount.bridge import LoopThread
from corbula.mount.fuse_operations import _VOLUME_CAPACITY, FuseOperations, FuseOSError
from corbula.mount.notices import drain_notices
from corbula.mount.tree import POSIX_NAMES, MountTree
from corbula.services.folder_service import FolderDTO, FolderItemDTO

_DATE = "2024-01-02T03:04:05+00:00"
_DATA = bytes((i * 7) % 256 for i in range(50_000))


class _Msg:
    file_name = "clip.bin"
    mime_type = "application/octet-stream"
    size = len(_DATA)
    date_iso = _DATE


class _Stream:
    size = len(_DATA)

    def __init__(self, opens: list[int] | None = None) -> None:
        self._opens = opens

    def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
        if self._opens is not None:
            self._opens.append(offset)

        async def _gen() -> AsyncGenerator[bytes, None]:
            pos = offset
            while pos < len(_DATA):
                yield _DATA[pos : pos + 8192]
                pos += 8192

        return _gen()


class _Folders:
    """Root -> 'Movies' (one file, one subfolder 'Sub'); mutable for writes."""

    def __init__(self) -> None:
        self.folders = [
            FolderDTO(id=1, parent_id=None, name="Movies", icon=None, sort_order=0),
            FolderDTO(id=2, parent_id=1, name="Sub", icon=None, sort_order=0),
        ]
        self.items = [FolderItemDTO(id=1, folder_id=1, chat_id=10, message_id=1)]
        self._next_id = 3

    async def list_folders(self) -> list[FolderDTO]:
        return list(self.folders)

    async def list_items(self, folder_id: int) -> list[FolderItemDTO]:
        return [i for i in self.items if i.folder_id == folder_id]

    async def create_folder(
        self, name: str, parent_id: int | None = None, icon: str | None = None
    ) -> FolderDTO:
        folder = FolderDTO(
            id=self._next_id, parent_id=parent_id, name=name, icon=icon, sort_order=0
        )
        self._next_id += 1
        self.folders.append(folder)
        return folder

    async def delete_folder(self, folder_id: int) -> bool:
        before = len(self.folders)
        self.folders = [f for f in self.folders if f.id != folder_id]
        return len(self.folders) != before

    async def delete_folder_if_empty(self, folder_id: int) -> bool:
        if any(f.parent_id == folder_id for f in self.folders):
            return False
        if any(i.folder_id == folder_id for i in self.items):
            return False
        return await self.delete_folder(folder_id)

    async def rename_folder(self, folder_id: int, new_name: str) -> bool:
        return any(f.id == folder_id for f in self.folders)

    async def move_folder(
        self, folder_id: int, new_parent_id: int | None, sort_order: int = 0
    ) -> bool:
        return any(f.id == folder_id for f in self.folders)

    async def resolve_upload_channel(self, folder_id: int) -> int | None:
        return 10

    async def unlink_message_by_ref(self, folder_id: int, chat_id: int, message_id: int) -> bool:
        before = len(self.items)
        self.items = [
            i
            for i in self.items
            if (i.folder_id, i.chat_id, i.message_id) != (folder_id, chat_id, message_id)
        ]
        return len(self.items) != before


class _Reader:
    def __init__(self) -> None:
        self.present = True
        self.stream_calls: list[tuple[int, int]] = []
        self.chunk_opens: list[int] = []

    async def resolve_message(self, chat_id: int, message_id: int) -> _Msg | None:
        return _Msg() if (chat_id, message_id) == (10, 1) else None

    async def stream_media(self, chat_id: int, message_id: int) -> _Stream | None:
        self.stream_calls.append((chat_id, message_id))
        return (
            _Stream(self.chunk_opens) if self.present and (chat_id, message_id) == (10, 1) else None
        )


class _Uploader:
    def __init__(self) -> None:
        self.calls: list[tuple[int, bytes, str, int]] = []

    async def upload_to_folder(
        self, folder_id: int, stream: IOBase, file_name: str, size: int
    ) -> object:
        self.calls.append((folder_id, stream.read(), file_name, size))
        return object()


class _Storage:
    def __init__(self, limit: int = 0, used: int = 0, fail: bool = False) -> None:
        self.limit = limit
        self.used = used
        self.fail = fail

    async def usage(self) -> Any:
        if self.fail:
            raise RuntimeError("storage unavailable")
        return SimpleNamespace(limit_bytes=self.limit, used_bytes=self.used)


class _Fixture:
    def __init__(self, loop_thread: LoopThread, storage: _Storage | None = None) -> None:
        self.folders = _Folders()
        self.reader = _Reader()
        self.uploader = _Uploader()
        self.storage = storage or _Storage()
        tree = MountTree(self.folders, self.reader, names=POSIX_NAMES)  # type: ignore[arg-type]
        self.ops = FuseOperations(
            tree=tree,
            reader=self.reader,  # type: ignore[arg-type]
            bridge=loop_thread.bridge(),
            uploader=self.uploader,  # type: ignore[arg-type]
            storage=self.storage,  # type: ignore[arg-type]
        )


@pytest.fixture(scope="module")
def loop_thread() -> Any:
    thread = LoopThread()
    yield thread
    thread.stop()


@pytest.fixture
def fx(loop_thread: LoopThread) -> _Fixture:
    drain_notices()
    return _Fixture(loop_thread)


def _errno_of(call: Any, *args: Any) -> int:
    with pytest.raises(FuseOSError) as exc:
        call(*args)
    return exc.value.errno


def test_getattr_root_dir_and_file(fx: _Fixture) -> None:
    root = fx.ops.getattr("/")
    assert stat.S_ISDIR(root["st_mode"])
    movies = fx.ops.getattr("/Movies")
    assert stat.S_ISDIR(movies["st_mode"])
    clip = fx.ops.getattr("/Movies/clip.bin")
    assert stat.S_ISREG(clip["st_mode"])
    assert clip["st_mode"] & 0o777 == 0o444
    assert clip["st_size"] == len(_DATA)
    assert clip["st_mtime"] > 0
    assert _errno_of(fx.ops.getattr, "/Nope") == errno.ENOENT


def test_readdir_lists_entries(fx: _Fixture) -> None:
    names = [name for name, _attrs, _off in fx.ops.readdir("/Movies", 0)]
    assert names == [".", "..", "Sub", "clip.bin"]
    assert _errno_of(fx.ops.readdir, "/Nope", 0) == errno.ENOENT


def test_open_read_release(fx: _Fixture) -> None:
    fh = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    assert fx.ops.read("/Movies/clip.bin", 1000, 0, fh) == _DATA[:1000]
    assert fx.ops.read("/Movies/clip.bin", 1000, 30_000, fh) == _DATA[30_000:31_000]
    fx.ops.release("/Movies/clip.bin", fh)
    assert _errno_of(fx.ops.read, "/Movies/clip.bin", 10, 0, fh) == errno.EBADF


def test_open_for_write_is_rejected(fx: _Fixture) -> None:
    assert _errno_of(fx.ops.open, "/Movies/clip.bin", os.O_WRONLY) == errno.EROFS
    assert _errno_of(fx.ops.open, "/Movies/clip.bin", os.O_RDWR) == errno.EROFS
    assert _errno_of(fx.ops.open, "/Movies", os.O_RDONLY) == errno.EISDIR
    assert _errno_of(fx.ops.open, "/Nope", os.O_RDONLY) == errno.ENOENT


def test_create_write_release_uploads(fx: _Fixture) -> None:
    fh = fx.ops.create("/Movies/new.bin", 0o644)
    assert fx.ops.write("/Movies/new.bin", b"hello ", 0, fh) == 6
    assert fx.ops.write("/Movies/new.bin", b"world", 6, fh) == 5
    assert fx.ops.getattr("/Movies/new.bin")["st_size"] == 11
    fx.ops.release("/Movies/new.bin", fh)
    assert fx.uploader.calls == [(1, b"hello world", "new.bin", 11)]


def test_create_at_root_is_rejected_with_notice(fx: _Fixture) -> None:
    assert _errno_of(fx.ops.create, "/loose.txt", 0o644) == errno.EACCES
    assert fx.uploader.calls == []


def test_create_reserved_is_rejected(fx: _Fixture) -> None:
    assert _errno_of(fx.ops.create, "/Movies/.DS_Store", 0o644) == errno.EACCES
    assert _errno_of(fx.ops.create, "/Movies/._clip.bin", 0o644) == errno.EACCES


def test_create_without_channel_records_notice(fx: _Fixture) -> None:
    async def _no_channel(folder_id: int) -> int | None:
        return None

    fx.folders.resolve_upload_channel = _no_channel  # type: ignore[method-assign]
    assert _errno_of(fx.ops.create, "/Movies/new.bin", 0o644) == errno.EACCES
    notices = drain_notices()
    assert len(notices) == 1
    assert "no upload" in notices[0] and "'Movies'" in notices[0]


def test_truncate_only_on_write_handles(fx: _Fixture) -> None:
    assert _errno_of(fx.ops.truncate, "/Movies/clip.bin", 0) == errno.EROFS
    fh = fx.ops.create("/Movies/new.bin", 0o644)
    fx.ops.write("/Movies/new.bin", b"abcdef", 0, fh)
    fx.ops.truncate("/Movies/new.bin", 3)
    fx.ops.release("/Movies/new.bin", fh)
    assert fx.uploader.calls == [(1, b"abc", "new.bin", 3)]


def test_unlink_removes_link(fx: _Fixture) -> None:
    fx.ops.unlink("/Movies/clip.bin")
    assert fx.folders.items == []
    assert _errno_of(fx.ops.unlink, "/Movies/clip.bin") == errno.ENOENT
    assert _errno_of(fx.ops.unlink, "/Movies/Sub") == errno.EISDIR


def test_unlink_during_write_discards_upload(fx: _Fixture) -> None:
    fh = fx.ops.create("/Movies/new.bin", 0o644)
    fx.ops.write("/Movies/new.bin", b"partial", 0, fh)
    fx.ops.unlink("/Movies/new.bin")
    fx.ops.release("/Movies/new.bin", fh)
    assert fx.uploader.calls == []


def test_mkdir_rmdir_rename(fx: _Fixture) -> None:
    fx.ops.mkdir("/Movies/NewSub", 0o755)
    assert any(f.name == "NewSub" for f in fx.folders.folders)
    assert _errno_of(fx.ops.mkdir, "/.Trash-1000", 0o755) == errno.EACCES

    assert _errno_of(fx.ops.rmdir, "/Movies") == errno.ENOTEMPTY
    assert _errno_of(fx.ops.rmdir, "/") == errno.EACCES
    assert _errno_of(fx.ops.rmdir, "/Nope") == errno.ENOENT
    fx.ops.rmdir("/Movies/NewSub")
    assert all(f.name != "NewSub" for f in fx.folders.folders)

    fx.ops.rename("/Movies/Sub", "/Movies/Renamed")
    assert _errno_of(fx.ops.rename, "/Movies/clip.bin", "/Movies/clip2.bin") == errno.EACCES
    assert _errno_of(fx.ops.rename, "/Movies/Sub", "/.Trash") == errno.EACCES


def test_statfs_reflects_storage_limit(loop_thread: LoopThread) -> None:
    fx = _Fixture(loop_thread, storage=_Storage(limit=100 * 4096, used=25 * 4096))
    out = fx.ops.statfs("/")
    assert out["f_blocks"] == 100
    assert out["f_bavail"] == 75


def test_statfs_falls_back_when_storage_unavailable(loop_thread: LoopThread) -> None:
    fx = _Fixture(loop_thread, storage=_Storage(fail=True))
    out = fx.ops.statfs("/")
    assert out["f_blocks"] == _VOLUME_CAPACITY // 4096


def test_metadata_noops_succeed(fx: _Fixture) -> None:
    assert fx.ops.chmod("/Movies/clip.bin", 0o600) == 0
    assert fx.ops.chown("/Movies/clip.bin", 0, 0) == 0
    assert fx.ops.utimens("/Movies/clip.bin") == 0
    assert fx.ops.flush("/Movies/clip.bin", 0) is None
    assert fx.ops.fsync("/Movies/clip.bin", 0, 0) is None


def test_dir_st_nlink_is_one_and_existing_create_mkdir_raise_eexist(fx: _Fixture) -> None:
    assert fx.ops.getattr("/Movies")["st_nlink"] == 1
    assert _errno_of(fx.ops.mkdir, "/Movies/Sub", 0o755) == errno.EEXIST
    assert _errno_of(fx.ops.create, "/Movies/clip.bin", 0o644) == errno.EEXIST
    assert _errno_of(fx.ops.create, "/Movies/Sub", 0o644) == errno.EEXIST


def test_truncate_honours_fh_and_rejects_read_or_missing(fx: _Fixture) -> None:
    fh = fx.ops.create("/Movies/ftrunc.bin", 0o644)
    fx.ops.write("/Movies/ftrunc.bin", b"abcdef", 0, fh)
    fx.ops.truncate("/Movies/ftrunc.bin", 2, fh=fh)
    fx.ops.flush("/Movies/ftrunc.bin", fh)
    fx.ops.release("/Movies/ftrunc.bin", fh)
    assert fx.uploader.calls == [(1, b"ab", "ftrunc.bin", 2)]

    rfh = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    assert _errno_of(fx.ops.truncate, "/Movies/clip.bin", 0, rfh) == errno.EROFS
    fx.ops.release("/Movies/clip.bin", rfh)
    assert _errno_of(fx.ops.truncate, "/Movies/missing.bin", 0) == errno.ENOENT


def test_flush_propagates_upload_errors_and_release_does_not_double_upload(
    loop_thread: LoopThread,
) -> None:
    from corbula.services.upload_service import FileTooLargeError, StorageLimitExceededError

    fx = _Fixture(loop_thread)
    fh = fx.ops.create("/Movies/ok.bin", 0o644)
    fx.ops.write("/Movies/ok.bin", b"ok", 0, fh)
    fx.ops.flush("/Movies/ok.bin", fh)
    fx.ops.release("/Movies/ok.bin", fh)
    assert len(fx.uploader.calls) == 1

    # StorageLimitExceededError -> ENOSPC on flush (prevents `mv` deleting source).
    async def _fail_quota(*args: Any, **kwargs: Any) -> object:
        raise StorageLimitExceededError(10, 95, 100)

    fx.uploader.upload_to_folder = _fail_quota  # type: ignore[method-assign]
    fh2 = fx.ops.create("/Movies/full.bin", 0o644)
    fx.ops.write("/Movies/full.bin", b"123", 0, fh2)
    assert _errno_of(fx.ops.flush, "/Movies/full.bin", fh2) == errno.ENOSPC
    fx.ops.release("/Movies/full.bin", fh2)

    # FileTooLargeError -> EFBIG on flush.
    async def _fail_size(*args: Any, **kwargs: Any) -> object:
        raise FileTooLargeError(10, 5)

    fx.uploader.upload_to_folder = _fail_size  # type: ignore[method-assign]
    fh3 = fx.ops.create("/Movies/huge.bin", 0o644)
    fx.ops.write("/Movies/huge.bin", b"123", 0, fh3)
    assert _errno_of(fx.ops.flush, "/Movies/huge.bin", fh3) == errno.EFBIG
    fx.ops.release("/Movies/huge.bin", fh3)

    # Generic upload failure -> EIO on flush.
    async def _fail_net(*args: Any, **kwargs: Any) -> object:
        raise RuntimeError("network down")

    fx.uploader.upload_to_folder = _fail_net  # type: ignore[method-assign]
    fh4 = fx.ops.create("/Movies/net.bin", 0o644)
    fx.ops.write("/Movies/net.bin", b"123", 0, fh4)
    assert _errno_of(fx.ops.flush, "/Movies/net.bin", fh4) == errno.EIO
    fx.ops.release("/Movies/net.bin", fh4)


def test_prewrite_quota_rejects_write_and_truncate_early(loop_thread: LoopThread) -> None:
    drain_notices()
    fx = _Fixture(loop_thread, storage=_Storage(limit=100, used=95))

    async def _cap() -> int:
        return 8

    fx.uploader.max_upload_size = _cap  # type: ignore[attr-defined]
    fh = fx.ops.create("/Movies/cap.bin", 0o644)
    assert fx.ops.write("/Movies/cap.bin", b"1234", 0, fh) == 4
    assert _errno_of(fx.ops.write, "/Movies/cap.bin", b"56", 4, fh) == errno.ENOSPC
    assert _errno_of(fx.ops.truncate, "/Movies/cap.bin", 9, fh) == errno.EFBIG
    assert drain_notices()
    # Closing without unlink after a capacity rejection must never upload partial bytes.
    fx.ops.flush("/Movies/cap.bin", fh)
    fx.ops.release("/Movies/cap.bin", fh)
    assert fx.uploader.calls == []


def test_flush_clears_writing_immediately_and_store_rejects_duplicate_key(
    loop_thread: LoopThread,
) -> None:
    from corbula.mount.fuse_operations import _WriteHandle
    from corbula.mount.writer import SpoolWriter

    fx = _Fixture(loop_thread)
    fh = fx.ops.create("/Movies/commit.bin", 0o644)
    fx.ops.write("/Movies/commit.bin", b"ok", 0, fh)
    # Concurrent _store for the same key discards the duplicate spool and raises EEXIST.
    dup_writer = SpoolWriter(fx.uploader, folder_id=1, file_name="commit.bin")  # type: ignore[arg-type]
    dup = _WriteHandle("/Movies/commit.bin", fx.ops._writing_key("/Movies/commit.bin"), dup_writer)
    assert _errno_of(fx.ops._store, dup) == errno.EEXIST
    assert dup_writer._spool.closed

    fx.ops.flush("/Movies/commit.bin", fh)
    assert fx.ops._writing == {}
    fx.ops.release("/Movies/commit.bin", fh)
    assert fx.uploader.calls == [(1, b"ok", "commit.bin", 2)]


def test_callback_exception_translation_and_destroy_cleanup(fx: _Fixture) -> None:
    rfh = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    assert fx.ops.read("/Movies/clip.bin", len(_DATA), 0, rfh) == _DATA
    assert fx.ops._part_cache.total_bytes == len(_DATA)
    wfh = fx.ops.create("/Movies/inflight.bin", 0o644)
    fx.ops.write("/Movies/inflight.bin", b"partial", 0, wfh)
    fx.ops.destroy("/")
    assert fx.ops._handles == {}
    assert fx.ops._writing == {}
    assert fx.ops._part_cache.total_bytes == 0
    assert _errno_of(fx.ops.read, "/Movies/clip.bin", 4, 0, rfh) == errno.EBADF
    assert fx.uploader.calls == []

    async def _boom(path: str) -> Any:
        raise RuntimeError("unexpected sqlite error")

    fx.ops._tree.resolve = _boom  # type: ignore[method-assign]
    assert _errno_of(fx.ops.getattr, "/Movies") == errno.EIO

    async def _timeout(path: str) -> Any:
        raise TimeoutError("timed out")

    fx.ops._tree.resolve = _timeout  # type: ignore[method-assign]
    assert _errno_of(fx.ops.getattr, "/Movies") == errno.ETIMEDOUT


def test_fuse_open_defers_stream_media_until_first_read(fx: _Fixture) -> None:
    fh = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    assert fx.reader.stream_calls == []
    fx.ops.release("/Movies/clip.bin", fh)
    assert fx.reader.stream_calls == []

    fh2 = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    assert fx.ops.read("/Movies/clip.bin", 64, 0, fh2) == _DATA[:64]
    assert fx.reader.stream_calls == [(10, 1)]
    fx.ops.release("/Movies/clip.bin", fh2)

    fh3 = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    fx.reader.present = False
    assert _errno_of(fx.ops.read, "/Movies/clip.bin", 16, 0, fh3) == errno.ENOENT
    fx.ops.release("/Movies/clip.bin", fh3)


def test_fuse_read_racing_with_release_closes_reader_and_raises_ebadf(fx: _Fixture) -> None:
    fh = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    handle = fx.ops._handles[fh]
    orig_read = handle.reader.read  # type: ignore[union-attr]

    async def _release_mid_read(offset: int, length: int) -> bytes:
        data = await orig_read(offset, length)
        with fx.ops._lock:
            handle.closed = True  # type: ignore[union-attr]
        return data

    handle.reader.read = _release_mid_read  # type: ignore[union-attr,method-assign]
    assert _errno_of(fx.ops.read, "/Movies/clip.bin", 64, 0, fh) == errno.EBADF
    assert handle.reader._gen is None  # type: ignore[union-attr]
    assert handle.reader._has_permit is False  # type: ignore[union-attr]
    fx.ops.release("/Movies/clip.bin", fh)


def test_fuse_release_clears_part_cache_even_if_reader_close_fails(fx: _Fixture) -> None:
    fh = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    handle = fx.ops._handles[fh]
    assert fx.ops.read("/Movies/clip.bin", len(_DATA), 0, fh) == _DATA
    assert fx.ops._part_cache.total_bytes == len(_DATA)

    async def _boom() -> None:
        raise TimeoutError("loop stuck")

    handle.reader.close = _boom  # type: ignore[union-attr,method-assign]
    fx.ops.release("/Movies/clip.bin", fh)
    assert fx.ops._part_cache.total_bytes == 0


def test_fuse_cancelled_mount_upload_raises_ecanceled_without_failure_notice(fx: _Fixture) -> None:
    import asyncio

    async def _cancelled_upload(
        folder_id: int, stream: IOBase, file_name: str, size: int
    ) -> object:
        raise asyncio.CancelledError

    fx.uploader.upload_to_folder = _cancelled_upload  # type: ignore[method-assign]
    drain_notices()
    fh = fx.ops.create("/Movies/cancelled.bin", 0o644)
    fx.ops.write("/Movies/cancelled.bin", b"abc", 0, fh)
    expected_errno = getattr(errno, "ECANCELED", errno.EIO)
    assert _errno_of(fx.ops.flush, "/Movies/cancelled.bin", fh) == expected_errno
    fx.ops.release("/Movies/cancelled.bin", fh)
    assert drain_notices() == []


def test_fuse_reopen_reuses_shared_part_cache_without_redownloading(fx: _Fixture) -> None:
    fh1 = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    assert fx.ops.read("/Movies/clip.bin", 1024, 0, fh1) == _DATA[:1024]
    fx.ops.release("/Movies/clip.bin", fh1)
    assert fx.reader.chunk_opens == [0]

    fh2 = fx.ops.open("/Movies/clip.bin", os.O_RDONLY)
    assert fx.ops.read("/Movies/clip.bin", 1024, 0, fh2) == _DATA[:1024]
    assert fx.reader.chunk_opens == [0]
    fx.ops.release("/Movies/clip.bin", fh2)
    fx.ops.destroy("/")
    assert fx.ops._part_cache.total_bytes == 0
