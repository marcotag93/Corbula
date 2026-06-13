"""FUSE filesystem operations over :class:`MountTree` (Linux / macOS).

The POSIX twin of :mod:`operations` (WinFsp): every real decision lives in
:mod:`tree` / :mod:`reader` / :mod:`writer`; this maps those onto fusepy's
callback protocol and marshals each async call onto the app loop through
:class:`AsyncBridge`. ``fuse`` (fusepy) is imported lazily with a fallback, so
the module imports — and its logic stays unit-testable — without libfuse.

Append-only, mirroring the WinFsp volume: ``create``/``write`` spool a new file
and upload it on ``release`` via :class:`UploadService` (the lone
``send_file``); ``unlink`` removes the DB link only; ``mkdir``/``rmdir``/dir
``rename`` go through :class:`FolderService`. In-place writes, overwrites and
renames of existing Telegram-backed files are rejected (``EROFS``/``EACCES``).
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import threading
from itertools import count
from typing import TYPE_CHECKING, Any

from ..services.upload_service import FileTooLargeError, StorageLimitExceededError
from .notices import record_notice
from .reader import DownloadThrottle, SequentialReader
from .tree import DirEntry, FileEntry, MountTree
from .writer import SpoolWriter

if TYPE_CHECKING:
    from ..services.storage_service import StorageService
    from ..services.upload_service import UploadService
    from ..telegram.readers import TelegramReader
    from .bridge import AsyncBridge

logger = logging.getLogger(__name__)

# Same bounded-write rules as the WinFsp glue
_WRITE_OP_TIMEOUT = 30.0
_UPLOAD_TIMEOUT = 600.0

# Large fixed capacity fallback so the file manager's free-space check never
# blocks a copy when the storage limit is unset or unavailable.
_VOLUME_CAPACITY = 1 << 50  # 1 PiB
_BLOCK_SIZE = 4096
_NAME_MAX = 255

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_TRUNC

try:  # pragma: no cover - exercised only with libfuse installed
    from fuse import FuseOSError, Operations

    _FUSE_AVAILABLE = True
except Exception:  # fusepy raises EnvironmentError when libfuse is missing

    class FuseOSError(OSError):  # type: ignore[no-redef]
        def __init__(self, errno_: int) -> None:
            super().__init__(errno_, os.strerror(errno_))

    Operations = object  # type: ignore[assignment,misc]
    _FUSE_AVAILABLE = False


class _FileHandle:
    __slots__ = ("entry", "reader")

    def __init__(self, entry: FileEntry, reader: SequentialReader) -> None:
        self.entry = entry
        self.reader = reader


class _WriteHandle:
    __slots__ = ("aborted", "path", "writer")

    def __init__(self, path: str, writer: SpoolWriter) -> None:
        self.path = path
        self.writer = writer
        self.aborted = False


class FuseOperations(Operations):
    """Map fusepy callbacks onto the bookmark-folder tree."""

    def __init__(
        self,
        tree: MountTree,
        reader: TelegramReader,
        bridge: AsyncBridge,
        uploader: UploadService,
        storage: StorageService,
        volume_label: str = "Telegram",
        throttle_limit: int = 2,
    ) -> None:
        self._tree = tree
        self._reader = reader
        self._bridge = bridge
        self._uploader = uploader
        self._storage = storage
        self._volume_label = volume_label
        self._throttle = DownloadThrottle(throttle_limit)
        self._uid = getattr(os, "getuid", lambda: 0)()
        self._gid = getattr(os, "getgid", lambda: 0)()
        self._handles: dict[int, _FileHandle | _WriteHandle] = {}
        self._writing: dict[str, _WriteHandle] = {}  # in-flight spools, by path
        self._next_fh = count(1)
        self._lock = threading.Lock()

    # -- helpers ---------------------------------------------------------------

    def _run_write(self, coro: Any, timeout: float = _WRITE_OP_TIMEOUT) -> Any:
        # Bounded + cancellable so a blocked loop can't orphan the volume or
        # wedge unmount (see the 2026-06-01 deadlock postmortem).
        return self._bridge.run(coro, timeout=timeout, cancel_on_timeout=True)

    def _store(self, handle: _FileHandle | _WriteHandle) -> int:
        with self._lock:
            fh = next(self._next_fh)
            self._handles[fh] = handle
            if isinstance(handle, _WriteHandle):
                self._writing[handle.path] = handle
        return fh

    def _handle(self, fh: int) -> _FileHandle | _WriteHandle:
        with self._lock:
            handle = self._handles.get(fh)
        if handle is None:
            raise FuseOSError(errno.EBADF)
        return handle

    def _dir_attrs(self) -> dict[str, Any]:
        return {
            "st_mode": stat.S_IFDIR | 0o755,
            "st_nlink": 2,
            "st_size": 0,
            "st_ctime": 0,
            "st_mtime": 0,
            "st_atime": 0,
            "st_uid": self._uid,
            "st_gid": self._gid,
        }

    def _file_attrs(self, entry: FileEntry) -> dict[str, Any]:
        # Existing media is read-only (0o444); in-place edits are also rejected
        # in open()/write(). POSIX unlink is governed by the directory, so the
        # mode never blocks delete (unlike the Windows READONLY attribute).
        return {
            "st_mode": stat.S_IFREG | 0o444,
            "st_nlink": 1,
            "st_size": entry.size,
            "st_ctime": entry.mtime,
            "st_mtime": entry.mtime,
            "st_atime": entry.mtime,
            "st_uid": self._uid,
            "st_gid": self._gid,
        }

    def _write_attrs(self, handle: _WriteHandle) -> dict[str, Any]:
        return {
            "st_mode": stat.S_IFREG | 0o644,
            "st_nlink": 1,
            "st_size": handle.writer.size,
            "st_ctime": 0,
            "st_mtime": 0,
            "st_atime": 0,
            "st_uid": self._uid,
            "st_gid": self._gid,
        }

    # -- lookup / volume --------------------------------------------------------

    def getattr(self, path: str, fh: int | None = None) -> dict[str, Any]:
        with self._lock:
            writing = self._writing.get(path)
        if writing is not None:
            return self._write_attrs(writing)
        entry = self._bridge.run(self._tree.resolve(path))
        if entry is None:
            raise FuseOSError(errno.ENOENT)
        if isinstance(entry, DirEntry):
            return self._dir_attrs()
        return self._file_attrs(entry)

    def readdir(self, path: str, fh: int) -> list[tuple[str, dict[str, Any], int]]:
        listing = self._bridge.run(self._tree.list_directory(path))
        if listing is None:
            raise FuseOSError(errno.ENOENT)
        entries = [(".", self._dir_attrs(), 0), ("..", self._dir_attrs(), 0)]
        entries += [(d.name, self._dir_attrs(), 0) for d in listing.dirs]
        entries += [(f.name, self._file_attrs(f), 0) for f in listing.files]
        return entries

    def statfs(self, path: str) -> dict[str, Any]:
        total = free = _VOLUME_CAPACITY
        # Reflect the user-set storage limit; any error/timeout falls back to
        # the large fixed capacity so the file manager is never blocked.
        try:
            usage = self._bridge.run(self._storage.usage(), timeout=2.0, cancel_on_timeout=True)
            if usage.limit_bytes > 0:
                total = usage.limit_bytes
                free = max(usage.limit_bytes - usage.used_bytes, 0)
        except Exception:
            logger.debug("statfs: storage usage unavailable", exc_info=True)
        return {
            "f_bsize": _BLOCK_SIZE,
            "f_frsize": _BLOCK_SIZE,
            "f_blocks": total // _BLOCK_SIZE,
            "f_bfree": free // _BLOCK_SIZE,
            "f_bavail": free // _BLOCK_SIZE,
            "f_files": 0,
            "f_ffree": 0,
            "f_namemax": _NAME_MAX,
        }

    # -- read ------------------------------------------------------------------

    def open(self, path: str, flags: int) -> int:
        if flags & _WRITE_FLAGS:
            raise FuseOSError(errno.EROFS)  # existing items never change in place
        entry = self._bridge.run(self._tree.resolve(path))
        if entry is None:
            raise FuseOSError(errno.ENOENT)
        if isinstance(entry, DirEntry):
            raise FuseOSError(errno.EISDIR)
        stream = self._bridge.run(self._reader.stream_media(entry.chat_id, entry.message_id))
        if stream is None:
            raise FuseOSError(errno.ENOENT)
        return self._store(_FileHandle(entry, SequentialReader(stream, self._throttle)))

    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        handle = self._handle(fh)
        if not isinstance(handle, _FileHandle):
            raise FuseOSError(errno.EBADF)
        return self._bridge.run(handle.reader.read(offset, size))

    # -- writes (append-only) ----------------------------------------------------

    def create(self, path: str, mode: int, fi: Any = None) -> int:
        # Refuse trash / indexer junk so deletes stay permanent unlinks and
        # Finder/indexers can't seed metadata files (see tree.NamePolicy).
        if self._tree.names.is_reserved(path):
            raise FuseOSError(errno.EACCES)
        target = self._run_write(self._tree.upload_target(path))
        if target is None:
            # No bound upload channel (or root): fail fast before spooling.
            self._notify_no_channel(path)
            raise FuseOSError(errno.EACCES)
        folder_id, name = target
        logger.info("Mount create: spooling %r into folder %s", name, folder_id)
        return self._store(_WriteHandle(path, SpoolWriter(self._uploader, folder_id, name)))

    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        handle = self._handle(fh)
        if not isinstance(handle, _WriteHandle):
            raise FuseOSError(errno.EROFS)
        return handle.writer.write(bytes(data), offset, False)

    def truncate(self, path: str, length: int, fh: int | None = None) -> None:
        with self._lock:
            handle = self._writing.get(path)
        if handle is None:
            raise FuseOSError(errno.EROFS)
        handle.writer.set_size(int(length), False)

    def release(self, path: str, fh: int) -> None:
        with self._lock:
            handle = self._handles.pop(fh, None)
            if isinstance(handle, _WriteHandle) and self._writing.get(handle.path) is handle:
                del self._writing[handle.path]
        if isinstance(handle, _FileHandle):
            self._bridge.run(handle.reader.close())
        elif isinstance(handle, _WriteHandle):
            self._finalize(handle)

    def _finalize(self, handle: _WriteHandle) -> None:
        # A finalize failure (no channel, FloodWait, network) must never escape
        # the callback as an unhandled FUSE exception — log, toast and drop it.
        if handle.aborted:
            handle.writer.discard()
            return
        logger.info("Mount upload: finalizing %r (%d bytes)", handle.path, handle.writer.size)
        try:
            self._run_write(handle.writer.finalize(), timeout=_UPLOAD_TIMEOUT)
        except (FileTooLargeError, StorageLimitExceededError) as exc:
            logger.warning("Mount upload rejected: %s", exc)
            record_notice(f"Couldn't add the copied file to the drive: {exc}")
            handle.writer.discard()
        except Exception:
            logger.exception("Mount upload failed; file was not added to the folder")
            record_notice(
                "Couldn't add the copied file to the drive — the upload failed. "
                "See the log for details."
            )
            handle.writer.discard()
        else:
            logger.info("Mount upload: %r added to the drive", handle.path)

    def _notify_no_channel(self, path: str) -> None:
        parts = self._tree.names.split(path)
        if len(parts) < 2:  # noqa: PLR2004 - root itself is not an uploadable folder
            return
        record_notice(
            f"Can't copy '{parts[-1]}' into '{parts[-2]}': that folder has no upload "
            "channel. In Corbula, right-click the folder and choose Set upload channel."
        )

    def unlink(self, path: str) -> None:
        with self._lock:
            writing = self._writing.pop(path, None)
        if writing is not None:
            # Deleting a file still being copied: drop the spool, upload nothing.
            writing.aborted = True
            return
        if not self._run_write(self._tree.unlink_path(path)):
            raise FuseOSError(errno.EACCES)

    def mkdir(self, path: str, mode: int) -> None:
        if self._tree.names.is_reserved(path):
            raise FuseOSError(errno.EACCES)
        if self._run_write(self._tree.create_directory(path)) is None:
            raise FuseOSError(errno.ENOENT)

    def rmdir(self, path: str) -> None:
        entry = self._run_write(self._tree.resolve(path))
        if entry is None:
            raise FuseOSError(errno.ENOENT)
        if not isinstance(entry, DirEntry) or entry.folder_id is None:
            raise FuseOSError(errno.EACCES)
        listing = self._run_write(self._tree.list_folder(entry.folder_id))
        if listing.dirs or listing.files:
            raise FuseOSError(errno.ENOTEMPTY)
        if not self._run_write(self._tree.delete_directory(path)):
            raise FuseOSError(errno.EACCES)

    def rename(self, old: str, new: str) -> None:
        # Only folders rename/move; Telegram-backed files have no rename concept.
        entry = self._run_write(self._tree.resolve(old))
        if entry is None:
            raise FuseOSError(errno.ENOENT)
        if not isinstance(entry, DirEntry) or self._tree.names.is_reserved(new):
            raise FuseOSError(errno.EACCES)
        if not self._run_write(self._tree.rename_directory(old, new)):
            raise FuseOSError(errno.EACCES)

    # -- accepted no-ops (mirror WinFsp set_basic_info) ---------------------------

    def chmod(self, path: str, mode: int) -> int:
        # Mode changes don't persist to Telegram; accepting them lets
        # `cp -p` / Finder finish a copy without a spurious error.
        return 0

    def chown(self, path: str, uid: int, gid: int) -> int:
        return 0

    def utimens(self, path: str, times: tuple[float, float] | None = None) -> int:
        return 0

    def flush(self, path: str, fh: int) -> None:
        return None

    def fsync(self, path: str, datasync: int, fh: int) -> None:
        return None
