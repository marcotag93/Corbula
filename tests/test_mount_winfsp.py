"""MountOperations (WinFsp) tests over in-memory fakes (no native WinFsp required)."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from io import IOBase
from types import SimpleNamespace
from typing import Any

import pytest

from corbula.mount import operations as ops_mod
from corbula.mount.bridge import LoopThread
from corbula.mount.notices import drain_notices
from corbula.mount.operations import (
    _FSP_CLEANUP_DELETE,
    MountOperations,
    NTStatusAccessDenied,
    NTStatusDirectoryNotEmpty,
    NTStatusDiskFull,
    NTStatusEndOfFile,
    NTStatusIoTimeout,
    NTStatusMediaWriteProtected,
    NTStatusObjectNameNotFound,
    NTStatusUnsuccessful,
)
from corbula.mount.tree import WINDOWS_NAMES, MountTree
from corbula.services.folder_service import FolderDTO, FolderItemDTO

_DATE = "2024-01-02T03:04:05+00:00"
_DATA = bytes((i * 11) % 256 for i in range(40_000))


class _FakeCreateOptions:
    FILE_DIRECTORY_FILE = 0x00000001


class _FakeSecurityDescriptor:
    def __init__(self, text: str) -> None:
        self.handle = f"sd:{text}"
        self.size = len(text)

    @classmethod
    def from_string(cls, text: str) -> _FakeSecurityDescriptor:
        return cls(text)


class _Msg:
    def __init__(self, name: str, size: int = len(_DATA)) -> None:
        self.file_name = name
        self.mime_type = "application/octet-stream"
        self.size = size
        self.date_iso = _DATE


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
    def __init__(self) -> None:
        self.folders = [
            FolderDTO(id=1, parent_id=None, name="Movies", icon=None, sort_order=0),
            FolderDTO(id=2, parent_id=1, name="Sub", icon=None, sort_order=0),
        ]
        self.items = [
            FolderItemDTO(id=1, folder_id=1, chat_id=10, message_id=1),
            FolderItemDTO(id=2, folder_id=1, chat_id=20, message_id=1),
            FolderItemDTO(id=3, folder_id=1, chat_id=10, message_id=2),
        ]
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
        self._msgs = {
            (10, 1): _Msg("clip.bin"),
            (20, 1): _Msg("other.bin"),
            (10, 2): _Msg("!first.bin"),
        }
        self.stream_calls: list[tuple[int, int]] = []
        self.chunk_opens: list[int] = []

    async def resolve_message(self, chat_id: int, message_id: int) -> _Msg | None:
        return self._msgs.get((chat_id, message_id))

    async def stream_media(self, chat_id: int, message_id: int) -> _Stream | None:
        self.stream_calls.append((chat_id, message_id))
        return _Stream(self.chunk_opens) if (chat_id, message_id) in self._msgs else None


class _Uploader:
    def __init__(self, cap: int | None = None) -> None:
        self.calls: list[tuple[int, bytes, str, int]] = []
        self._cap = cap

    async def max_upload_size(self) -> int:
        if self._cap is None:
            return 1 << 30
        return self._cap

    async def upload_to_folder(
        self, folder_id: int, stream: IOBase, file_name: str, size: int
    ) -> object:
        self.calls.append((folder_id, stream.read(), file_name, size))
        return object()


class _Storage:
    def __init__(self, limit: int = 0, used: int = 0) -> None:
        self.limit = limit
        self.used = used

    async def usage(self) -> Any:
        return SimpleNamespace(limit_bytes=self.limit, used_bytes=self.used)


class _Fixture:
    def __init__(
        self,
        loop_thread: LoopThread,
        *,
        storage: _Storage | None = None,
        uploader: _Uploader | None = None,
    ) -> None:
        self.folders = _Folders()
        self.reader = _Reader()
        self.uploader = uploader or _Uploader()
        self.storage = storage or _Storage()
        tree = MountTree(self.folders, self.reader, names=WINDOWS_NAMES)  # type: ignore[arg-type]
        self.ops = MountOperations(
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
def fx(loop_thread: LoopThread, monkeypatch: pytest.MonkeyPatch) -> _Fixture:
    drain_notices()
    monkeypatch.setattr(ops_mod, "_WINFSP_AVAILABLE", True)
    monkeypatch.setattr(ops_mod, "SecurityDescriptor", _FakeSecurityDescriptor)
    monkeypatch.setattr(ops_mod, "CREATE_FILE_CREATE_OPTIONS", _FakeCreateOptions)
    return _Fixture(loop_thread)


def test_explorer_copy_cancel_discards_without_partial_upload(fx: _Fixture) -> None:
    handle = fx.ops.create("\\Movies\\big.bin", 0, 0, 0, None, 0)
    assert fx.ops.write(handle, b"partial-data", 0, False, False) == 12
    # In-flight file is visible to get_security_by_name and allowed to delete on Cancel.
    attrs, _sd, _sz = fx.ops.get_security_by_name("\\Movies\\big.bin")
    assert attrs > 0
    fx.ops.can_delete(handle, "\\Movies\\big.bin")
    fx.ops.cleanup(handle, "\\Movies\\big.bin", _FSP_CLEANUP_DELETE)
    fx.ops.close(handle)

    assert fx.uploader.calls == []
    with pytest.raises(NTStatusObjectNameNotFound):
        fx.ops.get_security_by_name("\\Movies\\big.bin")


def test_create_write_cleanup_uploads_once(fx: _Fixture) -> None:
    handle = fx.ops.create("\\Movies\\new.bin", 0, 0, 0, None, 0)
    fx.ops.write(handle, b"hello", 0, False, False)
    fx.ops.cleanup(handle, "\\Movies\\new.bin", 0)
    fx.ops.close(handle)
    assert fx.uploader.calls == [(1, b"hello", "new.bin", 5)]


def test_read_directory_keeps_dots_first_and_resumes_deleted_marker(fx: _Fixture) -> None:
    dir_handle = fx.ops.open("\\Movies", 0, 0)
    full = fx.ops.read_directory(dir_handle, None)
    names = [e["file_name"] for e in full]
    # "." and ".." must come before "!first.bin" (ASCII '!' < '.').
    assert names[:3] == [".", "..", "!first.bin"]

    assert fx.ops.read_directory(dir_handle, ".")[0]["file_name"] == ".."
    assert fx.ops.read_directory(dir_handle, "..")[0]["file_name"] == "!first.bin"
    # Marker disappeared (e.g. deleted between calls): resume strictly after marker, never restart.
    resumed = [e["file_name"] for e in fx.ops.read_directory(dir_handle, "clip.bin")]
    assert resumed == ["other.bin"]
    assert [e["file_name"] for e in fx.ops.read_directory(dir_handle, "deleted-mid")] == [
        "other.bin"
    ]
    assert fx.ops.read_directory(dir_handle, "zzz") == []
    fx.ops.close(dir_handle)


def test_index_numbers_are_unique_across_dirs_and_channels(fx: _Fixture) -> None:
    root_h = fx.ops.open("\\", 0, 0)
    movies_h = fx.ops.open("\\Movies", 0, 0)
    sub_h = fx.ops.open("\\Movies\\Sub", 0, 0)
    f1_h = fx.ops.open("\\Movies\\clip.bin", 0, 0)
    f2_h = fx.ops.open("\\Movies\\other.bin", 0, 0)

    ids = {
        fx.ops.get_file_info(root_h)["index_number"],
        fx.ops.get_file_info(movies_h)["index_number"],
        fx.ops.get_file_info(sub_h)["index_number"],
        fx.ops.get_file_info(f1_h)["index_number"],
        fx.ops.get_file_info(f2_h)["index_number"],
    }
    assert 0 not in ids
    assert len(ids) == 5  # distinct even though clip.bin and other.bin share message_id=1
    fx.ops.close_all()


def test_can_delete_rejects_root_and_non_empty_dir(fx: _Fixture) -> None:
    root_h = fx.ops.open("\\", 0, 0)
    with pytest.raises(NTStatusAccessDenied):
        fx.ops.can_delete(root_h, "\\")
    movies_h = fx.ops.open("\\Movies", 0, 0)
    with pytest.raises(NTStatusDirectoryNotEmpty):
        fx.ops.can_delete(movies_h, "\\Movies")
    with pytest.raises(NTStatusObjectNameNotFound):
        fx.ops.can_delete(root_h, "\\Missing")
    fx.ops.close_all()


def test_rename_blocks_reserved_paths(fx: _Fixture) -> None:
    sub_h = fx.ops.open("\\Movies\\Sub", 0, 0)
    with pytest.raises(NTStatusAccessDenied):
        fx.ops.rename(sub_h, "\\Movies\\Sub", "\\$Recycle.Bin", False)
    with pytest.raises(NTStatusAccessDenied):
        fx.ops.rename(sub_h, "\\Movies\\Sub", "\\Movies\\desktop.ini", False)
    fx.ops.rename(sub_h, "\\Movies\\Sub", "\\Movies\\Renamed", False)
    fx.ops.close(sub_h)


def test_prewrite_caps_raise_disk_full_and_record_notice(
    loop_thread: LoopThread, monkeypatch: pytest.MonkeyPatch
) -> None:
    drain_notices()
    monkeypatch.setattr(ops_mod, "_WINFSP_AVAILABLE", True)
    monkeypatch.setattr(ops_mod, "SecurityDescriptor", _FakeSecurityDescriptor)
    monkeypatch.setattr(ops_mod, "CREATE_FILE_CREATE_OPTIONS", _FakeCreateOptions)
    fx = _Fixture(loop_thread, storage=_Storage(limit=100, used=95), uploader=_Uploader(cap=10))

    with pytest.raises(NTStatusDiskFull):
        fx.ops.create("\\Movies\\alloc.bin", 0, 0, 0, None, allocation_size=20)
    assert drain_notices()

    handle = fx.ops.create("\\Movies\\small.bin", 0, 0, 0, None, allocation_size=0)
    assert fx.ops.write(handle, b"1234", 0, False, False) == 4
    with pytest.raises(NTStatusDiskFull):
        fx.ops.set_file_size(handle, 6, False)
    with pytest.raises(NTStatusDiskFull):
        fx.ops.write(handle, b"56", 4, False, False)
    assert drain_notices()
    # Normal cleanup after a capacity rejection must discard rather than upload partial bytes.
    fx.ops.cleanup(handle, "\\Movies\\small.bin", 0)
    fx.ops.close(handle)
    assert fx.uploader.calls == []
    fx.ops.close_all()


def test_read_and_exception_translation_and_close_all(fx: _Fixture) -> None:
    fh = fx.ops.open("\\Movies\\clip.bin", 0, 0)
    assert fx.ops.read(fh, 0, 100) == _DATA[:100]
    assert fx.ops.read(fh, 100, len(_DATA) - 100) == _DATA[100:]
    with pytest.raises(NTStatusEndOfFile):
        fx.ops.read(fh, len(_DATA), 10)
    with pytest.raises(NTStatusMediaWriteProtected):
        fx.ops.write(fh, b"x", 0, False, False)

    wh = fx.ops.create("\\Movies\\inflight.bin", 0, 0, 0, None, 0)
    fx.ops.write(wh, b"abc", 0, False, False)
    assert fx.ops._part_cache.total_bytes == len(_DATA)
    fx.ops.close_all()
    assert fx.ops._handles == set()
    assert fx.ops._writing == {}
    assert fx.ops._part_cache.total_bytes == 0
    assert fx.uploader.calls == []

    async def _timeout(path: str) -> Any:
        raise TimeoutError("loop busy")

    fx.ops._tree.resolve = _timeout  # type: ignore[method-assign]
    with pytest.raises(NTStatusIoTimeout):
        fx.ops.get_security_by_name("\\Movies")

    async def _boom(path: str) -> Any:
        raise RuntimeError("db error")

    fx.ops._tree.resolve = _boom  # type: ignore[method-assign]
    with pytest.raises(NTStatusUnsuccessful):
        fx.ops.get_security_by_name("\\Movies")


def test_open_defers_stream_media_until_read_and_skips_unread_close(fx: _Fixture) -> None:
    fh = fx.ops.open("\\Movies\\clip.bin", 0, 0)
    # Attribute-only open/close must never invoke stream_media().
    assert fx.reader.stream_calls == []
    assert fx.ops.get_file_info(fh)["file_size"] == len(_DATA)
    fx.ops.close(fh)
    assert fx.reader.stream_calls == []

    # Reading opens stream_media lazily once.
    fh2 = fx.ops.open("\\Movies\\clip.bin", 0, 0)
    assert fx.reader.stream_calls == []
    assert fx.ops.read(fh2, 0, 32) == _DATA[:32]
    assert fx.ops.read(fh2, 32, 32) == _DATA[32:64]
    assert fx.reader.stream_calls == [(10, 1)]
    fx.ops.close(fh2)

    # File deleted on Telegram between open() and first read() -> ObjectNameNotFound.
    fh3 = fx.ops.open("\\Movies\\clip.bin", 0, 0)
    del fx.reader._msgs[(10, 1)]
    with pytest.raises(NTStatusObjectNameNotFound):
        fx.ops.read(fh3, 0, 16)
    fx.ops.close(fh3)


def test_read_directory_caches_pages_per_handle_and_resets_on_none_marker(fx: _Fixture) -> None:
    list_calls = 0
    orig_list_folder = fx.ops._tree.list_folder

    async def _counting_list_folder(folder_id: int | None) -> Any:
        nonlocal list_calls
        list_calls += 1
        return await orig_list_folder(folder_id)

    fx.ops._tree.list_folder = _counting_list_folder  # type: ignore[method-assign]

    dir_handle = fx.ops.open("\\Movies", 0, 0)
    first_page = fx.ops.read_directory(dir_handle, None)
    assert len(first_page) >= 5
    # Paginated follow-ups hit the per-handle cache without re-listing the tree.
    assert fx.ops.read_directory(dir_handle, ".")[0]["file_name"] == ".."
    assert fx.ops.read_directory(dir_handle, "..")[0]["file_name"] == "!first.bin"
    assert [e["file_name"] for e in fx.ops.read_directory(dir_handle, "clip.bin")] == ["other.bin"]
    assert fx.ops.read_directory(dir_handle, "zzz") == []
    assert list_calls == 1

    # Restarting with marker=None refreshes the snapshot.
    fx.ops.read_directory(dir_handle, None)
    assert list_calls == 2

    fx.ops.close(dir_handle)
    assert dir_handle.entries is None


def test_read_and_readdir_racing_with_close_do_not_leak_resources(fx: _Fixture) -> None:
    fh = fx.ops.open("\\Movies\\clip.bin", 0, 0)
    orig_read = fh.reader.read

    async def _close_mid_read(offset: int, length: int) -> bytes:
        data = await orig_read(offset, length)
        # Simulate close() racing while read() was in flight on the event loop.
        with fx.ops._lock:
            fh.closed = True
        return data

    fh.reader.read = _close_mid_read  # type: ignore[method-assign]
    with pytest.raises(NTStatusAccessDenied):
        fx.ops.read(fh, 0, 64)
    # Post-read close() tore down the opened generator and released the throttle permit.
    assert fh.reader._gen is None
    assert fh.reader._has_permit is False

    # Closing a directory handle mid-list_folder must not repopulate its cache.
    dh = fx.ops.open("\\Movies", 0, 0)
    orig_list = fx.ops._tree.list_folder

    async def _close_mid_list(folder_id: int | None) -> Any:
        listing = await orig_list(folder_id)
        fx.ops.close(dh)
        return listing

    fx.ops._tree.list_folder = _close_mid_list  # type: ignore[method-assign]
    fx.ops.read_directory(dh, None)
    assert dh.entries is None


def test_close_clears_part_cache_even_if_reader_close_fails(fx: _Fixture) -> None:
    fh = fx.ops.open("\\Movies\\clip.bin", 0, 0)
    assert fx.ops.read(fh, 0, len(_DATA)) == _DATA
    assert fx.ops._part_cache.total_bytes == len(_DATA)

    async def _boom() -> None:
        raise TimeoutError("loop stuck")

    fh.reader.close = _boom  # type: ignore[method-assign]
    fx.ops.close(fh)
    assert fx.ops._part_cache.total_bytes == 0


def test_cancelled_mount_upload_cleanup_discards_without_failure_notice(fx: _Fixture) -> None:
    import asyncio

    async def _cancelled_upload(
        folder_id: int, stream: IOBase, file_name: str, size: int
    ) -> object:
        raise asyncio.CancelledError

    fx.uploader.upload_to_folder = _cancelled_upload  # type: ignore[method-assign]
    drain_notices()
    handle = fx.ops.create("\\Movies\\cancelled.bin", 0, 0, 0, None, 0)
    fx.ops.write(handle, b"abc", 0, False, False)
    fx.ops.cleanup(handle, "\\Movies\\cancelled.bin", 0)
    fx.ops.close(handle)
    assert drain_notices() == []


def test_reopen_reuses_shared_part_cache_without_redownloading(fx: _Fixture) -> None:
    fh1 = fx.ops.open("\\Movies\\clip.bin", 0, 0)
    assert fx.ops.read(fh1, 0, 1024) == _DATA[:1024]
    fx.ops.close(fh1)
    assert fx.reader.chunk_opens == [0]

    # A second handle on the same file hits the shared PartCache without calling chunks().
    fh2 = fx.ops.open("\\Movies\\clip.bin", 0, 0)
    assert fx.ops.read(fh2, 0, 1024) == _DATA[:1024]
    assert fx.reader.chunk_opens == [0]
    fx.ops.close(fh2)
    fx.ops.close_all()
    assert fx.ops._part_cache.total_bytes == 0
