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

import concurrent.futures
import errno
import functools
import logging
import os
import stat
import threading
from collections.abc import Callable
from itertools import count
from typing import TYPE_CHECKING, Any, TypeVar

from ..services.upload_service import FileTooLargeError, StorageLimitExceededError
from .notices import record_notice
from .reader import _SHARED_CACHE_TTL, DownloadThrottle, PartCache, SequentialReader
from .tree import DirEntry, FileEntry, MountTree
from .writer import SpoolWriter

if TYPE_CHECKING:
    from ..services.storage_service import StorageService
    from ..services.upload_service import UploadService
    from ..telegram.readers import TelegramReader
    from .bridge import AsyncBridge

logger = logging.getLogger(__name__)

_F = TypeVar("_F", bound=Callable[..., Any])

# Differentiated bounded timeouts matching the WinFsp glue.
_META_OP_TIMEOUT = 30.0
_READ_OP_TIMEOUT = 60.0
_CLOSE_OP_TIMEOUT = 15.0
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


def _fuse_callback(fn: _F) -> _F:
    """Translate any non-FuseOSError exception so fusepy never calls fuse_exit()."""

    @functools.wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except FuseOSError:
            raise
        except FileNotFoundError as exc:
            raise FuseOSError(errno.ENOENT) from exc
        except FileTooLargeError as exc:
            logger.warning("FUSE %s rejected oversize file: %s", fn.__name__, exc)
            record_notice(f"Couldn't add the copied file to the drive: {exc}")
            raise FuseOSError(errno.EFBIG) from exc
        except StorageLimitExceededError as exc:
            logger.warning("FUSE %s rejected over-quota file: %s", fn.__name__, exc)
            record_notice(f"Couldn't add the copied file to the drive: {exc}")
            raise FuseOSError(errno.ENOSPC) from exc
        except TimeoutError as exc:
            logger.warning("FUSE %s timed out", fn.__name__)
            raise FuseOSError(errno.ETIMEDOUT) from exc
        except Exception as exc:
            logger.exception("FUSE %s failed", fn.__name__)
            raise FuseOSError(errno.EIO) from exc

    return _wrapped  # type: ignore[return-value]


class _FileHandle:
    __slots__ = ("closed", "entry", "reader", "touched")

    def __init__(self, entry: FileEntry, reader: SequentialReader) -> None:
        self.entry = entry
        self.reader = reader
        self.touched = False
        self.closed = False


class _WriteHandle:
    __slots__ = ("aborted", "finalized", "key", "path", "writer")

    def __init__(self, path: str, key: str, writer: SpoolWriter) -> None:
        self.path = path
        self.key = key
        self.writer = writer
        self.aborted = False
        self.finalized = False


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
        self._part_cache = PartCache(ttl_seconds=_SHARED_CACHE_TTL)
        self._uid = getattr(os, "getuid", lambda: 0)()
        self._gid = getattr(os, "getgid", lambda: 0)()
        self._handles: dict[int, _FileHandle | _WriteHandle] = {}
        self._writing: dict[str, _WriteHandle] = {}  # in-flight spools, by normalized key
        self._next_fh = count(1)
        self._lock = threading.Lock()

    # -- helpers ---------------------------------------------------------------

    def _run_meta(self, coro: Any) -> Any:
        return self._bridge.run(coro, timeout=_META_OP_TIMEOUT, cancel_on_timeout=True)

    def _run_read(self, coro: Any) -> Any:
        return self._bridge.run(coro, timeout=_READ_OP_TIMEOUT, cancel_on_timeout=True)

    def _run_write(self, coro: Any, timeout: float = _WRITE_OP_TIMEOUT) -> Any:
        # Bounded + cancellable so a blocked loop can't orphan the volume or
        # wedge unmount (see the 2026-06-01 deadlock postmortem).
        return self._bridge.run(coro, timeout=timeout, cancel_on_timeout=True)

    def _writing_key(self, path: str) -> str:
        return "/" + "/".join(self._tree.names.key(p) for p in self._tree.names.split(path))

    async def _write_limits(self) -> tuple[int | None, int, int]:
        max_file_size: int | None = None
        limit_bytes = 0
        used_bytes = 0
        get_cap = getattr(self._uploader, "max_upload_size", None)
        if callable(get_cap):
            try:
                max_file_size = int(await get_cap())
            except Exception:
                logger.debug("FUSE create: max_upload_size unavailable", exc_info=True)
        try:
            usage = await self._storage.usage()
            limit_bytes = int(usage.limit_bytes)
            used_bytes = int(usage.used_bytes)
        except Exception:
            logger.debug("FUSE create: storage usage unavailable", exc_info=True)
        return max_file_size, limit_bytes, used_bytes

    def _make_open(self, entry: FileEntry) -> Callable[[], Any]:
        async def _open() -> Any:
            return await self._reader.stream_media(entry.chat_id, entry.message_id)

        return _open

    def _make_refresh(self, entry: FileEntry) -> Callable[[], Any]:
        async def _refresh() -> Any:
            invalidate = getattr(self._reader, "invalidate_message", None)
            if callable(invalidate):
                invalidate(entry.chat_id, entry.message_id)
            return await self._reader.stream_media(entry.chat_id, entry.message_id)

        return _refresh

    def _store(self, handle: _FileHandle | _WriteHandle) -> int:
        with self._lock:
            if isinstance(handle, _WriteHandle) and handle.key in self._writing:
                duplicate = True
            else:
                duplicate = False
                fh = next(self._next_fh)
                self._handles[fh] = handle
                if isinstance(handle, _WriteHandle):
                    self._writing[handle.key] = handle
        if duplicate and isinstance(handle, _WriteHandle):
            handle.writer.discard()
            raise FuseOSError(errno.EEXIST)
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
            "st_nlink": 1,  # avoids GNU find leaf-optimization skipping subdirs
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

    @_fuse_callback
    def getattr(self, path: str, fh: int | None = None) -> dict[str, Any]:
        key = self._writing_key(path)
        with self._lock:
            writing = self._writing.get(key)
        if writing is not None:
            return self._write_attrs(writing)
        entry = self._run_meta(self._tree.resolve(path))
        if entry is None:
            raise FuseOSError(errno.ENOENT)
        if isinstance(entry, DirEntry):
            return self._dir_attrs()
        return self._file_attrs(entry)

    @_fuse_callback
    def readdir(self, path: str, fh: int) -> list[tuple[str, dict[str, Any], int]]:
        listing = self._run_meta(self._tree.list_directory(path))
        if listing is None:
            raise FuseOSError(errno.ENOENT)
        entries = [(".", self._dir_attrs(), 0), ("..", self._dir_attrs(), 0)]
        entries += [(d.name, self._dir_attrs(), 0) for d in listing.dirs]
        entries += [(f.name, self._file_attrs(f), 0) for f in listing.files]
        return entries

    @_fuse_callback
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

    @_fuse_callback
    def open(self, path: str, flags: int) -> int:
        if flags & _WRITE_FLAGS:
            raise FuseOSError(errno.EROFS)  # existing items never change in place
        entry = self._run_meta(self._tree.resolve(path))
        if entry is None:
            raise FuseOSError(errno.ENOENT)
        if isinstance(entry, DirEntry):
            raise FuseOSError(errno.EISDIR)
        reader = SequentialReader(
            None,
            self._throttle,
            open_stream=self._make_open(entry),
            refresh_stream=self._make_refresh(entry),
            cache=self._part_cache,
            cache_key=(entry.chat_id, entry.message_id),
        )
        return self._store(_FileHandle(entry, reader))

    @_fuse_callback
    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        with self._lock:
            handle = self._handles.get(fh)
            if not isinstance(handle, _FileHandle) or handle.closed:
                raise FuseOSError(errno.EBADF)
            handle.touched = True
        closed_after = False
        try:
            data = self._run_read(handle.reader.read(offset, size))
        finally:
            with self._lock:
                closed_after = handle.closed
            if closed_after:
                try:
                    self._bridge.run(
                        handle.reader.close(),
                        timeout=_CLOSE_OP_TIMEOUT,
                        cancel_on_timeout=True,
                    )
                except Exception:
                    handle.reader.clear_cache()
        if closed_after:
            raise FuseOSError(errno.EBADF)
        return data

    # -- writes (append-only) ----------------------------------------------------

    @_fuse_callback
    def create(self, path: str, mode: int, fi: Any = None) -> int:
        # Refuse trash / indexer junk so deletes stay permanent unlinks and
        # Finder/indexers can't seed metadata files (see tree.NamePolicy).
        if self._tree.names.is_reserved(path):
            raise FuseOSError(errno.EACCES)
        key = self._writing_key(path)
        with self._lock:
            in_flight = key in self._writing
        if in_flight or self._run_write(self._tree.resolve(path)) is not None:
            raise FuseOSError(errno.EEXIST)
        target = self._run_write(self._tree.upload_target(path))
        if target is None:
            # No bound upload channel (or root): fail fast before spooling.
            self._notify_no_channel(path)
            raise FuseOSError(errno.EACCES)
        folder_id, name = target
        max_file_size, limit_bytes, used_bytes = self._run_write(self._write_limits())
        logger.info("Mount create: spooling %r into folder %s", name, folder_id)
        writer = SpoolWriter(
            self._uploader,
            folder_id,
            name,
            max_file_size=max_file_size,
            storage_limit_bytes=limit_bytes,
            storage_used_bytes=used_bytes,
        )
        return self._store(_WriteHandle(path, key, writer))

    @_fuse_callback
    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        handle = self._handle(fh)
        if not isinstance(handle, _WriteHandle):
            raise FuseOSError(errno.EROFS)
        try:
            return handle.writer.write(bytes(data), offset, False)
        except (FileTooLargeError, StorageLimitExceededError):
            with self._lock:
                handle.aborted = True
            raise

    @_fuse_callback
    def truncate(self, path: str, length: int, fh: int | None = None) -> None:
        handle: _FileHandle | _WriteHandle | None
        if fh is not None:
            handle = self._handle(fh)
        else:
            key = self._writing_key(path)
            with self._lock:
                handle = self._writing.get(key)
            if handle is None:
                entry = self._run_meta(self._tree.resolve(path))
                if entry is None:
                    raise FuseOSError(errno.ENOENT)
                if isinstance(entry, DirEntry):
                    raise FuseOSError(errno.EISDIR)
                raise FuseOSError(errno.EROFS)
        if not isinstance(handle, _WriteHandle):
            raise FuseOSError(errno.EROFS)
        try:
            handle.writer.set_size(int(length), False)
        except (FileTooLargeError, StorageLimitExceededError):
            with self._lock:
                handle.aborted = True
            raise

    @_fuse_callback
    def flush(self, path: str, fh: int) -> None:
        with self._lock:
            handle = self._handles.get(fh)
        if not isinstance(handle, _WriteHandle):
            return None
        # Finalize on flush() so close(2) receives EFBIG/ENOSPC/EIO and `mv`
        # aborts instead of deleting the source file.
        self._finalize(handle, raise_on_error=True)
        return None

    @_fuse_callback
    def release(self, path: str, fh: int) -> None:
        needs_close = False
        with self._lock:
            handle = self._handles.pop(fh, None)
            if isinstance(handle, _FileHandle):
                handle.closed = True
                needs_close = handle.touched
            elif isinstance(handle, _WriteHandle) and self._writing.get(handle.key) is handle:
                del self._writing[handle.key]
        if isinstance(handle, _FileHandle):
            if not needs_close:
                return
            try:
                self._bridge.run(
                    handle.reader.close(), timeout=_CLOSE_OP_TIMEOUT, cancel_on_timeout=True
                )
            except Exception:
                handle.reader.clear_cache()
                logger.debug("FUSE release: failed closing reader for %r", path, exc_info=True)
        elif isinstance(handle, _WriteHandle):
            self._finalize(handle, raise_on_error=False)

    def _clear_writing(self, handle: _WriteHandle) -> None:
        with self._lock:
            if self._writing.get(handle.key) is handle:
                del self._writing[handle.key]

    def _fail_finalize(
        self,
        handle: _WriteHandle,
        err_no: int,
        exc: Exception,
        *,
        notice: str | None = None,
        raise_on_error: bool,
    ) -> None:
        if notice is not None:
            record_notice(notice)
        self._clear_writing(handle)
        handle.writer.discard()
        if raise_on_error:
            raise FuseOSError(err_no) from exc

    def _finalize(self, handle: _WriteHandle, *, raise_on_error: bool) -> None:
        with self._lock:
            if handle.finalized:
                return
            handle.finalized = True
            aborted = handle.aborted
        if aborted:
            self._clear_writing(handle)
            handle.writer.discard()
            return
        logger.info("Mount upload: finalizing %r (%d bytes)", handle.path, handle.writer.size)
        try:
            self._run_write(handle.writer.finalize(), timeout=_UPLOAD_TIMEOUT)
        except concurrent.futures.CancelledError as exc:
            logger.info("Mount upload canceled: %r", handle.path)
            self._fail_finalize(
                handle,
                getattr(errno, "ECANCELED", errno.EIO),
                exc,
                raise_on_error=raise_on_error,
            )
        except FileTooLargeError as exc:
            logger.warning("Mount upload rejected: %s", exc)
            self._fail_finalize(
                handle,
                errno.EFBIG,
                exc,
                notice=f"Couldn't add the copied file to the drive: {exc}",
                raise_on_error=raise_on_error,
            )
        except StorageLimitExceededError as exc:
            logger.warning("Mount upload rejected: %s", exc)
            self._fail_finalize(
                handle,
                errno.ENOSPC,
                exc,
                notice=f"Couldn't add the copied file to the drive: {exc}",
                raise_on_error=raise_on_error,
            )
        except TimeoutError as exc:
            logger.warning("Mount upload timed out for %r", handle.path)
            self._fail_finalize(
                handle,
                errno.ETIMEDOUT,
                exc,
                notice="Couldn't add the copied file to the drive — the upload timed out.",
                raise_on_error=raise_on_error,
            )
        except Exception as exc:
            logger.exception("Mount upload failed; file was not added to the folder")
            self._fail_finalize(
                handle,
                errno.EIO,
                exc,
                notice=(
                    "Couldn't add the copied file to the drive — the upload failed. "
                    "See the log for details."
                ),
                raise_on_error=raise_on_error,
            )
        else:
            self._clear_writing(handle)
            self._tree.invalidate_cache()
            logger.info("Mount upload: %r added to the drive", handle.path)

    def _notify_no_channel(self, path: str) -> None:
        parts = self._tree.names.split(path)
        if len(parts) < 2:  # noqa: PLR2004 - root itself is not an uploadable folder
            return
        record_notice(
            f"Can't copy '{parts[-1]}' into '{parts[-2]}': that folder has no upload "
            "channel. In Corbula, right-click the folder and choose Set upload channel."
        )

    @_fuse_callback
    def unlink(self, path: str) -> None:
        key = self._writing_key(path)
        with self._lock:
            writing = self._writing.pop(key, None)
            if writing is not None:
                writing.aborted = True
        if writing is not None:
            # Deleting a file still being copied: drop the spool, upload nothing.
            writing.writer.discard()
            return
        entry = self._run_write(self._tree.resolve(path))
        if entry is None:
            raise FuseOSError(errno.ENOENT)
        if isinstance(entry, DirEntry):
            raise FuseOSError(errno.EISDIR)
        if not self._run_write(self._tree.unlink_path(path)):
            raise FuseOSError(errno.ENOENT)

    @_fuse_callback
    def mkdir(self, path: str, mode: int) -> None:
        if self._tree.names.is_reserved(path):
            raise FuseOSError(errno.EACCES)
        key = self._writing_key(path)
        with self._lock:
            in_flight = key in self._writing
        if in_flight or self._run_write(self._tree.resolve(path)) is not None:
            raise FuseOSError(errno.EEXIST)
        if self._run_write(self._tree.create_directory(path)) is None:
            raise FuseOSError(errno.ENOENT)

    @_fuse_callback
    def rmdir(self, path: str) -> None:
        entry = self._run_write(self._tree.resolve(path))
        if entry is None:
            raise FuseOSError(errno.ENOENT)
        if not isinstance(entry, DirEntry):
            raise FuseOSError(errno.ENOTDIR)
        if entry.folder_id is None:
            raise FuseOSError(errno.EACCES)
        listing = self._run_write(self._tree.list_folder(entry.folder_id))
        if listing.dirs or listing.files:
            raise FuseOSError(errno.ENOTEMPTY)
        if not self._run_write(self._tree.delete_directory(path)):
            raise FuseOSError(errno.ENOTEMPTY)

    @_fuse_callback
    def rename(self, old: str, new: str) -> None:
        # Only folders rename/move; Telegram-backed files have no rename concept.
        entry = self._run_write(self._tree.resolve(old))
        if entry is None:
            raise FuseOSError(errno.ENOENT)
        if not isinstance(entry, DirEntry) or self._tree.names.is_reserved(new):
            raise FuseOSError(errno.EACCES)
        if not self._run_write(self._tree.rename_directory(old, new)):
            raise FuseOSError(errno.EACCES)

    def close_all(self) -> None:
        """Close all open readers and discard all in-flight spools on unmount."""
        readers_to_close: list[SequentialReader] = []
        writers_to_discard: list[SpoolWriter] = []
        with self._lock:
            handles = list(self._handles.values())
            for handle in handles:
                if isinstance(handle, _FileHandle):
                    handle.closed = True
                    if handle.touched:
                        readers_to_close.append(handle.reader)
                elif isinstance(handle, _WriteHandle):
                    handle.aborted = True
                    writers_to_discard.append(handle.writer)
            self._handles.clear()
            self._writing.clear()
        for reader in readers_to_close:
            try:
                self._bridge.run(reader.close(), timeout=_CLOSE_OP_TIMEOUT, cancel_on_timeout=True)
            except Exception:
                logger.debug("FUSE close_all: failed closing reader", exc_info=True)
        for writer in writers_to_discard:
            writer.discard()
        self._part_cache.clear()

    def destroy(self, path: str) -> None:
        self.close_all()

    # -- accepted no-ops (mirror WinFsp set_basic_info) ---------------------------

    @_fuse_callback
    def chmod(self, path: str, mode: int) -> int:
        # Mode changes don't persist to Telegram; accepting them lets
        # `cp -p` / Finder finish a copy without a spurious error.
        return 0

    @_fuse_callback
    def chown(self, path: str, uid: int, gid: int) -> int:
        return 0

    @_fuse_callback
    def utimens(self, path: str, times: tuple[float, float] | None = None) -> int:
        return 0

    @_fuse_callback
    def fsync(self, path: str, datasync: int, fh: int) -> None:
        return None
