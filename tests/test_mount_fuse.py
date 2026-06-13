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

    def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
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
    async def resolve_message(self, chat_id: int, message_id: int) -> _Msg | None:
        return _Msg() if (chat_id, message_id) == (10, 1) else None

    async def stream_media(self, chat_id: int, message_id: int) -> _Stream | None:
        return _Stream() if (chat_id, message_id) == (10, 1) else None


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
        self.uploader = _Uploader()
        self.storage = storage or _Storage()
        tree = MountTree(self.folders, _Reader(), names=POSIX_NAMES)  # type: ignore[arg-type]
        self.ops = FuseOperations(
            tree=tree,
            reader=_Reader(),  # type: ignore[arg-type]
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
    assert _errno_of(fx.ops.unlink, "/Movies/clip.bin") == errno.EACCES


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
