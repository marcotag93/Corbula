"""Out-of-process spike: mount a fake bookmark tree and exercise the real volume.

No Telethon, no DB — just in-memory fakes — so it validates the host callback
wiring (operations.py / fuse_operations.py / manager.py) and file-manager-style
access end to end: reads, plus it append-only writes (upload on close,
mkdir, delete = unlink). On Windows it mounts through WinFsp at a drive letter;
on Linux/macOS through FUSE at a directory (a temp dir by default).

Run from the project venv:
    python scripts/mount_spike.py [MOUNTPOINT]                 # correctness assertions
    python scripts/mount_spike.py --bench [MOUNTPOINT] [SIZE_MB]  # sequential-read throughput

`--bench` serves one large in-memory file and times a full sequential read off
the drive, isolating the mount plumbing (host <-> AsyncBridge <-> reader) from
the Telegram link. A high number means mount overhead is negligible and any
in-app slowness is the network/player, not the mount.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import time
from collections.abc import AsyncGenerator
from typing import ClassVar

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from corbula.mount.backend import backend_available, driver_hint
from corbula.mount.bridge import LoopThread
from corbula.mount.manager import MountManager
from corbula.services.folder_service import FolderDTO, FolderItemDTO

_WINDOWS = sys.platform == "win32"
_DATE = "2024-01-02T03:04:05+00:00"
_FILE_DATA = bytes((i * 7) % 256 for i in range(200_000))


def _root(mountpoint: str) -> str:
    return mountpoint + "\\" if mountpoint.endswith(":") else mountpoint


def _path(mountpoint: str, *parts: str) -> str:
    return os.path.join(_root(mountpoint), *parts)


def _default_mountpoint() -> str:
    return "Y:" if _WINDOWS else tempfile.mkdtemp(prefix="corbula-spike-")


def _cleanup_mountpoint(mountpoint: str) -> None:
    if not _WINDOWS:
        with contextlib.suppress(OSError):
            os.rmdir(mountpoint)


class _Msg:
    file_name = "clip.bin"
    mime_type = "application/octet-stream"
    size = len(_FILE_DATA)
    date_iso = _DATE


class _Stream:
    mime_type = "application/octet-stream"
    file_name = "clip.bin"
    size = len(_FILE_DATA)

    def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
        async def _gen() -> AsyncGenerator[bytes, None]:
            pos = offset
            while pos < len(_FILE_DATA):
                yield _FILE_DATA[pos : pos + 65536]
                pos += 65536

        return _gen()


class _FakeFolders:
    # Root -> "Movies"; Movies holds one file and a subfolder "Sub".
    def __init__(self) -> None:
        self._folders: list[FolderDTO] = [
            FolderDTO(id=1, parent_id=None, name="Movies", icon=None, sort_order=0),
            FolderDTO(id=2, parent_id=1, name="Sub", icon=None, sort_order=0),
        ]
        self._items: list[FolderItemDTO] = [
            FolderItemDTO(id=1, folder_id=1, chat_id=10, message_id=1),
        ]
        self._next_id = 3

    async def list_folders(self) -> list[FolderDTO]:
        return list(self._folders)

    async def list_items(self, folder_id: int) -> list[FolderItemDTO]:
        return [i for i in self._items if i.folder_id == folder_id]

    async def create_folder(
        self, name: str, parent_id: int | None = None, icon: str | None = None
    ) -> FolderDTO:
        folder = FolderDTO(
            id=self._next_id, parent_id=parent_id, name=name, icon=icon, sort_order=0
        )
        self._next_id += 1
        self._folders.append(folder)
        return folder

    async def delete_folder(self, folder_id: int) -> bool:
        before = len(self._folders)
        self._folders = [f for f in self._folders if f.id != folder_id]
        return len(self._folders) != before

    async def delete_folder_if_empty(self, folder_id: int) -> bool:
        if any(f.parent_id == folder_id for f in self._folders):
            return False
        if any(i.folder_id == folder_id for i in self._items):
            return False
        return await self.delete_folder(folder_id)

    async def rename_folder(self, folder_id: int, new_name: str) -> bool:
        return any(f.id == folder_id for f in self._folders)

    async def move_folder(
        self, folder_id: int, new_parent_id: int | None, sort_order: int = 0
    ) -> bool:
        return any(f.id == folder_id for f in self._folders)

    async def resolve_upload_channel(self, folder_id: int) -> int | None:
        return 10  # every folder resolves to a channel in the spike

    async def unlink_message_by_ref(self, folder_id: int, chat_id: int, message_id: int) -> bool:
        before = len(self._items)
        self._items = [
            i
            for i in self._items
            if (i.folder_id, i.chat_id, i.message_id) != (folder_id, chat_id, message_id)
        ]
        return len(self._items) != before


class _FakeUploader:
    def __init__(self) -> None:
        self.calls: list[tuple[int, bytes, str]] = []

    async def upload_to_folder(
        self, folder_id: int, stream: io.IOBase, file_name: str, size: int
    ) -> object:
        self.calls.append((folder_id, stream.read(), file_name))
        return object()


class _FakeReader:
    async def resolve_message(self, chat_id: int, message_id: int) -> _Msg | None:
        return _Msg() if (chat_id, message_id) == (10, 1) else None

    async def stream_media(self, chat_id: int, message_id: int) -> _Stream | None:
        return _Stream() if (chat_id, message_id) == (10, 1) else None


def _check(label: str, ok: bool) -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    return ok


def _check_reads(mountpoint: str) -> bool:
    passed = True
    root = sorted(os.listdir(_root(mountpoint)))
    passed &= _check(f"root lists ['Movies'] (got {root})", root == ["Movies"])

    movies = sorted(os.listdir(_path(mountpoint, "Movies")))
    passed &= _check(
        f"Movies lists ['Sub', 'clip.bin'] (got {movies})", movies == ["Sub", "clip.bin"]
    )

    path = _path(mountpoint, "Movies", "clip.bin")
    st = os.stat(path)
    passed &= _check(
        f"clip.bin size == {len(_FILE_DATA)} (got {st.st_size})", st.st_size == len(_FILE_DATA)
    )

    with open(path, "rb") as fh:
        whole = fh.read()
    passed &= _check("sequential read returns identical bytes", whole == _FILE_DATA)

    with open(path, "rb") as fh:
        fh.seek(123_456)
        chunk = fh.read(1000)
    passed &= _check("random seek read matches", chunk == _FILE_DATA[123_456:124_456])
    return passed


def _check_writes(mountpoint: str, folders: _FakeFolders, uploader: _FakeUploader) -> bool:
    passed = True
    upload_data = b"fresh upload payload"
    with open(_path(mountpoint, "Movies", "new.bin"), "wb") as fh:
        fh.write(upload_data)
    # FUSE delivers the release callback (which finalizes the upload)
    # asynchronously after close(), so wait bounded for it to land.
    deadline = time.monotonic() + 5.0
    while not uploader.calls and time.monotonic() < deadline:
        time.sleep(0.05)
    passed &= _check(
        f"new file uploaded into folder 1 (calls={uploader.calls!r})",
        uploader.calls == [(1, upload_data, "new.bin")],
    )

    os.mkdir(_path(mountpoint, "Movies", "NewSub"))
    names = {f.name for f in folders._folders}
    passed &= _check(f"mkdir created folder (folders={sorted(names)})", "NewSub" in names)

    os.remove(_path(mountpoint, "Movies", "clip.bin"))
    passed &= _check(
        f"delete unlinked clip.bin (items={folders._items!r})",
        all(i.message_id != 1 for i in folders._items),
    )

    try:
        with open(_path(mountpoint, "loose.txt"), "wb") as fh:
            fh.write(b"nope")
        passed &= _check("file at root rejected (no bound channel)", False)
    except OSError:
        passed &= _check("file at root rejected (no bound channel)", True)

    # The OS trash must be refused so deletes stay permanent (no storm).
    junk = "$Recycle.Bin" if _WINDOWS else ".Trash-1000"
    try:
        os.mkdir(_path(mountpoint, junk))
        passed &= _check(f"{junk} creation rejected", False)
    except OSError:
        passed &= _check(f"{junk} creation rejected", True)
    return passed


def main(mountpoint: str) -> int:
    loop_thread = LoopThread()
    folders = _FakeFolders()
    uploader = _FakeUploader()
    manager = MountManager(
        mountpoint=mountpoint,
        loop=loop_thread.loop,
        folders=folders,  # type: ignore[arg-type]
        reader=_FakeReader(),  # type: ignore[arg-type]
        uploader=uploader,  # type: ignore[arg-type]
        volume_label="SpikeFS",
    )
    print(f"Mounting fake tree at {mountpoint} ...")
    manager.mount()
    # Everything after a successful mount runs under try/finally so even a
    # Ctrl-C during the settle second never leaves a live volume behind.
    try:
        time.sleep(1.0)  # let the volume settle
        passed = _check_reads(mountpoint)
        passed &= _check_writes(mountpoint, folders, uploader)
    finally:
        print("Unmounting ...")
        manager.unmount()
        loop_thread.stop()
        _cleanup_mountpoint(mountpoint)

    print("\nRESULT:", "ALL PASS" if passed else "FAILURES")
    return 0 if passed else 1


### Benchmark mode (--bench): large in-memory file, timed sequential read ###

_BLOCK = bytes((i * 31) % 256 for i in range(1 << 20))  # 1 MiB reused block


class _BenchMsg:
    file_name = "big.bin"
    mime_type = "application/octet-stream"
    date_iso = _DATE

    def __init__(self, size: int) -> None:
        self.size = size


class _BenchStream:
    mime_type = "application/octet-stream"
    file_name = "big.bin"

    def __init__(self, size: int) -> None:
        self.size = size

    def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
        async def _gen() -> AsyncGenerator[bytes, None]:
            pos = offset
            while pos < self.size:
                n = min(len(_BLOCK), self.size - pos)
                yield _BLOCK[:n]
                pos += n

        return _gen()


class _BenchFolders:
    _FOLDERS: ClassVar[list[FolderDTO]] = [
        FolderDTO(id=1, parent_id=None, name="Bench", icon=None, sort_order=0),
    ]

    async def list_folders(self) -> list[FolderDTO]:
        return list(self._FOLDERS)

    async def list_items(self, folder_id: int) -> list[FolderItemDTO]:
        if folder_id == 1:
            return [FolderItemDTO(id=1, folder_id=1, chat_id=10, message_id=1)]
        return []


class _BenchReader:
    def __init__(self, size: int) -> None:
        self._size = size

    async def resolve_message(self, chat_id: int, message_id: int) -> _BenchMsg | None:
        return _BenchMsg(self._size) if (chat_id, message_id) == (10, 1) else None

    async def stream_media(self, chat_id: int, message_id: int) -> _BenchStream | None:
        return _BenchStream(self._size) if (chat_id, message_id) == (10, 1) else None


def _read_all(path: str, bufsize: int = 4 << 20) -> tuple[int, float]:
    total = 0
    start = time.perf_counter()
    with open(path, "rb", buffering=0) as fh:
        while True:
            block = fh.read(bufsize)
            if not block:
                break
            total += len(block)
    return total, time.perf_counter() - start


def _report(label: str, size: int, seconds: float) -> None:
    mb = size / (1 << 20)
    rate = mb / seconds if seconds else 0.0
    print(
        f"  {label}: {mb:,.0f} MiB in {seconds:,.2f}s  =>  "
        f"{rate:,.1f} MiB/s  =  {rate * 8:,.1f} Mbit/s"
    )


def run_bench(mountpoint: str, size_mb: int) -> int:
    size = size_mb << 20
    loop_thread = LoopThread()
    manager = MountManager(
        mountpoint=mountpoint,
        loop=loop_thread.loop,
        folders=_BenchFolders(),  # type: ignore[arg-type]
        reader=_BenchReader(size),  # type: ignore[arg-type]
        volume_label="BenchFS",
    )
    print(f"Mounting {size_mb} MiB fake file at {mountpoint} ...")
    manager.mount()
    try:
        time.sleep(1.0)  # let the volume settle
        path = _path(mountpoint, "Bench", "big.bin")
        _report("cold read", *_read_all(path))
        _report("warm read", *_read_all(path))
    finally:
        print("Unmounting ...")
        manager.unmount()
        loop_thread.stop()
        _cleanup_mountpoint(mountpoint)
    return 0


if __name__ == "__main__":
    if not backend_available():
        print(driver_hint())
        print("Install with: uv sync --extra mount (plus the platform driver above).")
        raise SystemExit(2)
    argv = sys.argv[1:]
    if "--bench" in argv:
        rest = [a for a in argv if a != "--bench"]
        bench_mount = rest[0] if rest else ("N:" if _WINDOWS else _default_mountpoint())
        bench_size = int(rest[1]) if len(rest) > 1 else 256
        raise SystemExit(run_bench(bench_mount, bench_size))
    raise SystemExit(main(argv[0] if argv else _default_mountpoint()))
