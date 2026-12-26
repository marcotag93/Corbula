"""WinFsp filesystem operations over :class:`MountTree` (read-only).

Thin glue: every real decision lives in :mod:`tree` / :mod:`reader`; this maps
those onto the WinFsp callback protocol and marshals each async call onto the
app loop through :class:`AsyncBridge`. ``winfspy`` is imported lazily so the
package works without the native WinFsp driver installed.

Append-only: ``create``/``write`` spool a new file and upload it on
``cleanup`` via :class:`UploadService` (the lone ``send_file``); ``unlink`` and
folder ``mkdir``/``rename``/``delete`` go through :class:`FolderService`. In-place
writes, overwrites and renames of existing Telegram-backed files are rejected —
those items stay read-only.
"""

from __future__ import annotations

import bisect
import concurrent.futures
import functools
import hashlib
import logging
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

_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_NOT_CONTENT_INDEXED = 0x2000  # keep the Search Indexer (whole-file reads) out
_EPOCH_AS_FILETIME = 11644473600  # seconds between 1601-01-01 and 1970-01-01
_FSP_CLEANUP_DELETE = 0x01  # WinFsp cleanup flag: the handle is closing to delete

# Differentiated bounded timeouts for WinFsp callbacks marshaled onto the loop.
_META_OP_TIMEOUT = 30.0
_READ_OP_TIMEOUT = 60.0
_CLOSE_OP_TIMEOUT = 15.0
_WRITE_OP_TIMEOUT = 30.0  # create / mkdir / unlink / rename / can_delete (DB only)
_UPLOAD_TIMEOUT = 600.0  # finalize: spool upload through Telethon

# The volume is Telegram-backed and effectively unbounded
_VOLUME_CAPACITY = 1 << 50  # 1 PiB
_INDEX_MASK_61 = (1 << 61) - 1
_DIR_INDEX_BIT = 1 << 61
_WRITE_INDEX_BIT = 1 << 62

try:  # pragma: no cover - exercised only with WinFsp installed
    from winfspy import CREATE_FILE_CREATE_OPTIONS, BaseFileSystemOperations
    from winfspy import plumbing as _winfspy_plumbing
    from winfspy.plumbing import (
        NTStatusAccessDenied,
        NTStatusDirectoryNotEmpty,
        NTStatusEndOfFile,
        NTStatusMediaWriteProtected,
        NTStatusObjectNameNotFound,
        SecurityDescriptor,
    )

    NTStatusError = getattr(_winfspy_plumbing, "NTStatusError", NTStatusAccessDenied.__bases__[0])

    def _ntstatus_cls(name: str, code: int) -> type[Exception]:
        existing = getattr(_winfspy_plumbing, name, None)
        if isinstance(existing, type) and issubclass(existing, Exception):
            return existing
        attrs: dict[str, Any] = {}
        sample: Any | None = None
        try:
            sample = NTStatusAccessDenied()
        except Exception:
            sample = None
        for attr in ("value", "status", "status_code", "code"):
            if hasattr(NTStatusAccessDenied, attr) or (
                sample is not None and hasattr(sample, attr)
            ):
                attrs[attr] = code
        return type(name, (NTStatusError,), attrs)

    NTStatusDiskFull = _ntstatus_cls("NTStatusDiskFull", 0xC000007F)
    NTStatusIoTimeout = _ntstatus_cls("NTStatusIoTimeout", 0xC00000B5)
    NTStatusUnsuccessful = _ntstatus_cls("NTStatusUnsuccessful", 0xC0000001)
    _WINFSP_AVAILABLE = True
except Exception:  # pragma: no cover - winfspy raises RuntimeError/OSError without WinFsp driver
    BaseFileSystemOperations = object  # type: ignore[assignment,misc]

    class NTStatusError(Exception):  # type: ignore[no-redef]
        pass

    class NTStatusAccessDenied(NTStatusError):  # type: ignore[no-redef]  # noqa: N818
        pass

    class NTStatusDirectoryNotEmpty(NTStatusError):  # type: ignore[no-redef]  # noqa: N818
        pass

    class NTStatusDiskFull(NTStatusError):  # type: ignore[no-redef]  # noqa: N818
        pass

    class NTStatusEndOfFile(NTStatusError):  # type: ignore[no-redef]  # noqa: N818
        pass

    class NTStatusIoTimeout(NTStatusError):  # type: ignore[no-redef]  # noqa: N818
        pass

    class NTStatusMediaWriteProtected(NTStatusError):  # type: ignore[no-redef]  # noqa: N818
        pass

    class NTStatusObjectNameNotFound(NTStatusError):  # type: ignore[no-redef]  # noqa: N818
        pass

    class NTStatusUnsuccessful(NTStatusError):  # type: ignore[no-redef]  # noqa: N818
        pass

    CREATE_FILE_CREATE_OPTIONS = None
    SecurityDescriptor = None  # type: ignore[assignment]
    _WINFSP_AVAILABLE = False


def _winfsp_callback(fn: _F) -> _F:
    """Translate raw Python exceptions into deterministic NTSTATUS codes."""

    @functools.wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except NTStatusError:
            raise
        except FileNotFoundError as exc:
            raise NTStatusObjectNameNotFound() from exc
        except (FileTooLargeError, StorageLimitExceededError) as exc:
            logger.warning("WinFsp %s rejected write: %s", fn.__name__, exc)
            record_notice(f"Couldn't add the copied file to the drive: {exc}")
            raise NTStatusDiskFull() from exc
        except TimeoutError as exc:
            logger.warning("WinFsp %s timed out", fn.__name__)
            raise NTStatusIoTimeout() from exc
        except Exception as exc:
            logger.exception("WinFsp %s failed", fn.__name__)
            raise NTStatusUnsuccessful() from exc

    return _wrapped  # type: ignore[return-value]


def _filetime(epoch_seconds: float) -> int:
    return int((epoch_seconds + _EPOCH_AS_FILETIME) * 10_000_000)


def _dir_index(folder_id: int | None) -> int:
    if folder_id is None:
        return 1
    return _DIR_INDEX_BIT | (folder_id & _INDEX_MASK_61)


def _file_index(chat_id: int, message_id: int) -> int:
    digest = hashlib.blake2b(f"{chat_id}:{message_id}".encode(), digest_size=8).digest()
    val = int.from_bytes(digest, "little") & _INDEX_MASK_61
    return val if val >= 2 else val + 2  # noqa: PLR2004


class _DirHandle:
    __slots__ = ("children", "entries", "entry", "names")

    def __init__(self, entry: DirEntry) -> None:
        self.entry = entry
        self.entries: list[dict[str, Any]] | None = None
        self.children: list[dict[str, Any]] | None = None
        self.names: list[str] | None = None


class _FileHandle:
    __slots__ = ("closed", "entry", "reader", "touched")

    def __init__(self, entry: FileEntry, reader: SequentialReader) -> None:
        self.entry = entry
        self.reader = reader
        self.touched = False
        self.closed = False


class _WriteHandle:
    __slots__ = ("aborted", "finalized", "index_number", "key", "path", "writer")

    def __init__(self, path: str, key: str, writer: SpoolWriter, index_number: int) -> None:
        self.path = path
        self.key = key
        self.writer = writer
        self.index_number = index_number
        self.aborted = False
        self.finalized = False


class MountOperations(BaseFileSystemOperations):  # pragma: no cover - needs WinFsp
    """Map WinFsp callbacks onto the bookmark-folder tree."""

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
        if not _WINFSP_AVAILABLE:
            raise RuntimeError("winfspy is not installed; install the 'mount' extra")
        super().__init__()
        self._tree = tree
        self._reader = reader
        self._bridge = bridge
        self._uploader = uploader
        self._storage = storage
        self._volume_label = volume_label
        self._throttle = DownloadThrottle(throttle_limit)
        self._part_cache = PartCache(ttl_seconds=_SHARED_CACHE_TTL)
        self._security = SecurityDescriptor.from_string(
            "O:BAG:BAD:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;WD)"
        )
        self._lock = threading.Lock()
        self._handles: set[_DirHandle | _FileHandle | _WriteHandle] = set()
        self._writing: dict[str, _WriteHandle] = {}
        self._write_seq = count(1)

    # -- helpers --------------------------------------------------------------

    def _run_meta(self, coro: Any) -> Any:
        return self._bridge.run(coro, timeout=_META_OP_TIMEOUT, cancel_on_timeout=True)

    def _run_read(self, coro: Any) -> Any:
        return self._bridge.run(coro, timeout=_READ_OP_TIMEOUT, cancel_on_timeout=True)

    def _run_write(self, coro: Any, timeout: float = _WRITE_OP_TIMEOUT) -> Any:
        # Bounded + cancellable
        return self._bridge.run(coro, timeout=timeout, cancel_on_timeout=True)

    def _writing_key(self, file_name: str) -> str:
        return "\\".join(self._tree.names.key(p) for p in self._tree.names.split(file_name))

    def _track(self, handle: _DirHandle | _FileHandle | _WriteHandle) -> None:
        with self._lock:
            self._handles.add(handle)
            if isinstance(handle, _WriteHandle):
                self._writing[handle.key] = handle

    async def _write_limits(self) -> tuple[int | None, int, int]:
        max_file_size: int | None = None
        limit_bytes = 0
        used_bytes = 0
        get_cap = getattr(self._uploader, "max_upload_size", None)
        if callable(get_cap):
            try:
                max_file_size = int(await get_cap())
            except Exception:
                logger.debug("WinFsp create: max_upload_size unavailable", exc_info=True)
        try:
            usage = await self._storage.usage()
            limit_bytes = int(usage.limit_bytes)
            used_bytes = int(usage.used_bytes)
        except Exception:
            logger.debug("WinFsp create: storage usage unavailable", exc_info=True)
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

    # -- volume ---------------------------------------------------------------

    @_winfsp_callback
    def get_volume_info(self) -> dict[str, Any]:
        total = free = _VOLUME_CAPACITY
        # Reflect the user-set storage limit (total = limit, free = limit - used)
        # when one is configured. The StorageService TTL-caches usage so this
        # frequently-polled callback rarely hits the loop.
        try:
            usage = self._bridge.run(self._storage.usage(), timeout=2.0, cancel_on_timeout=True)
            if usage.limit_bytes > 0:
                total = usage.limit_bytes
                free = max(usage.limit_bytes - usage.used_bytes, 0)
        except Exception:
            logger.debug("get_volume_info: storage usage unavailable", exc_info=True)
        return {
            "total_size": total,
            "free_size": free,
            "volume_label": self._volume_label,
        }

    @_winfsp_callback
    def set_volume_label(self, volume_label: str) -> dict[str, Any]:
        raise NTStatusAccessDenied()

    # -- lookup ---------------------------------------------------------------

    @_winfsp_callback
    def get_security_by_name(self, file_name: str) -> tuple[int, Any, int]:
        key = self._writing_key(file_name)
        with self._lock:
            writing = self._writing.get(key)
        if writing is not None:
            return _FILE_ATTRIBUTE_NOT_CONTENT_INDEXED, self._security.handle, self._security.size
        entry = self._run_meta(self._tree.resolve(file_name))
        if entry is None:
            raise NTStatusObjectNameNotFound()
        attributes = self._attributes(entry)
        return attributes, self._security.handle, self._security.size

    def _attributes(self, entry: DirEntry | FileEntry) -> int:
        # Files are NOT marked READONLY: a read-only attribute makes Windows
        # demand it be cleared (a write) before deleting, which would fail the
        # unlink.
        if isinstance(entry, DirEntry):
            return _FILE_ATTRIBUTE_DIRECTORY | _FILE_ATTRIBUTE_NOT_CONTENT_INDEXED
        return _FILE_ATTRIBUTE_NOT_CONTENT_INDEXED

    def _dir_info(self, folder_id: int | None = None) -> dict[str, Any]:
        return {
            "file_attributes": _FILE_ATTRIBUTE_DIRECTORY | _FILE_ATTRIBUTE_NOT_CONTENT_INDEXED,
            "allocation_size": 0,
            "file_size": 0,
            "creation_time": 0,
            "last_access_time": 0,
            "last_write_time": 0,
            "change_time": 0,
            "index_number": _dir_index(folder_id),
        }

    def _file_info(self, entry: DirEntry | FileEntry) -> dict[str, Any]:
        if isinstance(entry, DirEntry):
            return self._dir_info(entry.folder_id)
        ft = _filetime(entry.mtime)
        return {
            "file_attributes": _FILE_ATTRIBUTE_NOT_CONTENT_INDEXED,
            "allocation_size": entry.size,
            "file_size": entry.size,
            "creation_time": ft,
            "last_access_time": ft,
            "last_write_time": ft,
            "change_time": ft,
            "index_number": _file_index(entry.chat_id, entry.message_id),
        }

    # -- open / close ---------------------------------------------------------

    @_winfsp_callback
    def open(
        self, file_name: str, create_options: int, granted_access: int
    ) -> _DirHandle | _FileHandle:
        entry = self._run_meta(self._tree.resolve(file_name))
        if entry is None:
            raise NTStatusObjectNameNotFound()
        if isinstance(entry, DirEntry):
            handle: _DirHandle | _FileHandle = _DirHandle(entry)
            self._track(handle)
            return handle
        reader = SequentialReader(
            None,
            self._throttle,
            open_stream=self._make_open(entry),
            refresh_stream=self._make_refresh(entry),
            cache=self._part_cache,
            cache_key=(entry.chat_id, entry.message_id),
        )
        handle = _FileHandle(entry, reader)
        self._track(handle)
        return handle

    def close(self, file_context: _DirHandle | _FileHandle | _WriteHandle) -> None:
        needs_close = False
        with self._lock:
            self._handles.discard(file_context)
            if isinstance(file_context, _DirHandle):
                file_context.entries = None
                file_context.children = None
                file_context.names = None
            elif isinstance(file_context, _FileHandle):
                file_context.closed = True
                needs_close = file_context.touched
            elif (
                isinstance(file_context, _WriteHandle)
                and self._writing.get(file_context.key) is file_context
            ):
                del self._writing[file_context.key]
        if isinstance(file_context, _FileHandle):
            if not needs_close:
                return
            try:
                self._bridge.run(
                    file_context.reader.close(),
                    timeout=_CLOSE_OP_TIMEOUT,
                    cancel_on_timeout=True,
                )
            except Exception:
                file_context.reader.clear_cache()
                logger.debug("WinFsp close: failed closing reader", exc_info=True)
        elif isinstance(file_context, _WriteHandle):
            file_context.writer.discard()

    @_winfsp_callback
    def cleanup(self, file_context: object, file_name: str | None, flags: int) -> None:
        if flags & _FSP_CLEANUP_DELETE:
            self._cleanup_delete(file_context, file_name)
        elif isinstance(file_context, _WriteHandle):
            self._cleanup_write(file_context, file_name)

    def _cleanup_delete(self, file_context: object, file_name: str | None) -> None:
        if isinstance(file_context, _WriteHandle):
            with self._lock:
                file_context.aborted = True
                if self._writing.get(file_context.key) is file_context:
                    del self._writing[file_context.key]
            file_context.writer.discard()
            return
        if file_name is None:
            return
        key = self._writing_key(file_name)
        with self._lock:
            writing = self._writing.pop(key, None)
            if writing is not None:
                writing.aborted = True
        if writing is not None:
            writing.writer.discard()
            return
        self._delete(file_context, file_name)

    def _cleanup_write(self, file_context: _WriteHandle, file_name: str | None) -> None:
        with self._lock:
            if self._writing.get(file_context.key) is file_context:
                del self._writing[file_context.key]
            aborted = file_context.finalized or file_context.aborted
            if not aborted:
                file_context.finalized = True
        if aborted:
            file_context.writer.discard()
            return
        # Last handle closing on a freshly written file: upload it now. A
        # finalize failure (no channel, FloodWait, network) must never escape
        # the callback as an unhandled winfspy exception — log and drop it.
        size = file_context.writer.size
        logger.info("Mount upload: finalizing %r (%d bytes)", file_name, size)
        try:
            self._run_write(file_context.writer.finalize(), timeout=_UPLOAD_TIMEOUT)
        except concurrent.futures.CancelledError:
            logger.info("Mount upload canceled: %r", file_name)
            file_context.writer.discard()
        except (FileTooLargeError, StorageLimitExceededError) as exc:
            logger.warning("Mount upload rejected: %s", exc)
            record_notice(f"Couldn't add the copied file to the drive: {exc}")
            file_context.writer.discard()
        except Exception:
            logger.exception("Mount upload failed; file was not added to the folder")
            record_notice(
                "Couldn't add the copied file to the drive — the upload failed. "
                "See the log for details."
            )
            file_context.writer.discard()
        else:
            self._tree.invalidate_cache()
            logger.info("Mount upload: %r added to the drive", file_name)

    def close_all(self) -> None:
        """Close all open readers and discard all in-flight spools on unmount."""
        readers_to_close: list[SequentialReader] = []
        writers_to_discard: list[SpoolWriter] = []
        with self._lock:
            handles = list(self._handles)
            for handle in handles:
                if isinstance(handle, _DirHandle):
                    handle.entries = None
                    handle.children = None
                    handle.names = None
                elif isinstance(handle, _FileHandle):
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
                self._bridge.run(
                    reader.close(),
                    timeout=_CLOSE_OP_TIMEOUT,
                    cancel_on_timeout=True,
                )
            except Exception:
                logger.debug("WinFsp close_all: failed closing reader", exc_info=True)
        for writer in writers_to_discard:
            writer.discard()
        self._part_cache.clear()

    # -- read -----------------------------------------------------------------

    @_winfsp_callback
    def get_file_info(
        self, file_context: _DirHandle | _FileHandle | _WriteHandle
    ) -> dict[str, Any]:
        if isinstance(file_context, _WriteHandle):
            return self._write_info(file_context)
        return self._file_info(file_context.entry)

    def _write_info(self, handle: _WriteHandle) -> dict[str, Any]:
        return {
            "file_attributes": _FILE_ATTRIBUTE_NOT_CONTENT_INDEXED,
            "allocation_size": handle.writer.size,
            "file_size": handle.writer.size,
            "creation_time": 0,
            "last_access_time": 0,
            "last_write_time": 0,
            "change_time": 0,
            "index_number": handle.index_number,
        }

    @_winfsp_callback
    def read(self, file_context: _DirHandle | _FileHandle, offset: int, length: int) -> bytes:
        if not isinstance(file_context, _FileHandle):
            raise NTStatusAccessDenied()
        with self._lock:
            if file_context.closed:
                raise NTStatusAccessDenied()
            file_context.touched = True
        closed_after = False
        try:
            data = self._run_read(file_context.reader.read(offset, length))
        finally:
            with self._lock:
                closed_after = file_context.closed
            if closed_after:
                try:
                    self._bridge.run(
                        file_context.reader.close(),
                        timeout=_CLOSE_OP_TIMEOUT,
                        cancel_on_timeout=True,
                    )
                except Exception:
                    file_context.reader.clear_cache()
        if closed_after:
            raise NTStatusAccessDenied()
        if not data:
            raise NTStatusEndOfFile()
        return data

    @_winfsp_callback
    def read_directory(
        self, file_context: _DirHandle | _FileHandle, marker: str | None
    ) -> list[dict[str, Any]]:
        if not isinstance(file_context, _DirHandle):
            raise NTStatusAccessDenied()
        entries: list[dict[str, Any]] | None = None
        children: list[dict[str, Any]] | None = None
        names: list[str] | None = None
        if marker is not None:
            with self._lock:
                entries = file_context.entries
                children = file_context.children
                names = file_context.names
        if entries is None or children is None or names is None:
            listing = self._run_meta(self._tree.list_folder(file_context.entry.folder_id))
            children = [
                {"file_name": child.name, **self._file_info(child)}
                for child in (*listing.dirs, *listing.files)
            ]
            children.sort(key=lambda e: e["file_name"])
            entries = []
            if file_context.entry.folder_id is not None:  # not root: keep . and .. first
                entries.append({"file_name": ".", **self._dir_info(file_context.entry.folder_id)})
                entries.append({"file_name": "..", **self._dir_info(None)})
            entries.extend(children)
            names = [e["file_name"] for e in children]
            with self._lock:
                if file_context in self._handles:
                    file_context.entries = entries
                    file_context.children = children
                    file_context.names = names
        if marker is None:
            return list(entries)
        if file_context.entry.folder_id is not None:
            if marker == ".":
                return entries[1:]
            if marker == "..":
                return entries[2:]
        return children[bisect.bisect_right(names, marker) :]

    @_winfsp_callback
    def get_security(self, file_context: object) -> Any:
        return self._security

    # -- writes (append-only) -------------------------------------------------

    @_winfsp_callback
    def create(
        self,
        file_name: str,
        create_options: int,
        granted_access: int,
        file_attributes: int,
        security_descriptor: Any,
        allocation_size: int,
    ) -> _DirHandle | _WriteHandle:
        # Refuse the Recycle Bin / shell junk so Explorer deletes permanently
        # (a plain unlink) instead of recycling, which would storm the volume.
        if self._tree.names.is_reserved(file_name):
            raise NTStatusAccessDenied()
        if create_options & CREATE_FILE_CREATE_OPTIONS.FILE_DIRECTORY_FILE:
            entry = self._run_write(self._tree.create_directory(file_name))
            if entry is None:
                raise NTStatusObjectNameNotFound()
            dir_handle = _DirHandle(entry)
            self._track(dir_handle)
            return dir_handle
        target = self._run_write(self._tree.upload_target(file_name))
        if target is None:
            # No bound upload channel here (or root/reserved): fail fast before
            # spooling the whole file, instead of blowing up later in finalize.
            self._notify_no_channel(file_name)
            raise NTStatusAccessDenied()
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
        if allocation_size > 0:
            try:
                writer.set_size(int(allocation_size), True)
            except BaseException:
                writer.discard()
                raise
        key = self._writing_key(file_name)
        idx = _WRITE_INDEX_BIT | (next(self._write_seq) & _INDEX_MASK_61)
        handle = _WriteHandle(file_name, key, writer, idx)
        self._track(handle)
        return handle

    def _notify_no_channel(self, file_name: str) -> None:
        # Windows can only show a generic "Access denied"; record an actionable
        # message for the GUI to toast. Only for a real destination folder -- skip
        # the drive root and shell junk ($Recycle.Bin etc.).
        if self._tree.names.is_reserved(file_name):
            return
        parts = self._tree.names.split(file_name)
        if not parts:
            return
        *ancestors, leaf = parts
        if not ancestors:
            return  # at the drive root, which is not an uploadable folder
        record_notice(
            f"Can't copy '{leaf}' into '{ancestors[-1]}': that folder has no upload "
            "channel. In Corbula, right-click the folder and choose Set upload channel."
        )

    @_winfsp_callback
    def overwrite(self, file_context: object, *args: object, **kwargs: object) -> None:
        # New file opened with CREATE_ALWAYS: fine. Existing item: read-only.
        if not isinstance(file_context, _WriteHandle):
            raise NTStatusMediaWriteProtected()
        file_context.writer.truncate()

    @_winfsp_callback
    def write(
        self,
        file_context: object,
        buffer: Any,
        offset: int,
        write_to_end_of_file: bool,
        constrained_io: bool,
    ) -> int:
        if not isinstance(file_context, _WriteHandle):
            raise NTStatusMediaWriteProtected()  # existing items never change in place
        try:
            return file_context.writer.write(
                bytes(buffer), offset, write_to_end_of_file, constrained_io
            )
        except (FileTooLargeError, StorageLimitExceededError):
            with self._lock:
                file_context.aborted = True
            raise

    @_winfsp_callback
    def set_basic_info(
        self, file_context: object, *args: object, **kwargs: object
    ) -> dict[str, Any]:
        # No-op: attribute/timestamp changes don't persist to Telegram.
        return self.get_file_info(file_context)  # type: ignore[arg-type]

    @_winfsp_callback
    def set_file_size(self, file_context: object, new_size: int, set_allocation_size: bool) -> None:
        if not isinstance(file_context, _WriteHandle):
            raise NTStatusMediaWriteProtected()
        try:
            file_context.writer.set_size(int(new_size), bool(set_allocation_size))
        except (FileTooLargeError, StorageLimitExceededError):
            with self._lock:
                file_context.aborted = True
            raise

    @_winfsp_callback
    def flush(self, file_context: object) -> None:
        return None

    @_winfsp_callback
    def can_delete(self, file_context: object, file_name: str) -> None:
        if isinstance(file_context, _WriteHandle):
            return
        key = self._writing_key(file_name)
        with self._lock:
            if key in self._writing:
                return
        entry = self._run_write(self._tree.resolve(file_name))
        if entry is None:
            raise NTStatusObjectNameNotFound()
        if isinstance(entry, DirEntry):
            if entry.folder_id is None:
                raise NTStatusAccessDenied()
            listing = self._run_write(self._tree.list_folder(entry.folder_id))
            if listing.dirs or listing.files:
                raise NTStatusDirectoryNotEmpty()

    @_winfsp_callback
    def rename(
        self, file_context: object, file_name: str, new_file_name: str, replace_if_exists: bool
    ) -> None:
        if not isinstance(file_context, _DirHandle) or self._tree.names.is_reserved(new_file_name):
            raise NTStatusAccessDenied()
        if not self._run_write(self._tree.rename_directory(file_name, new_file_name)):
            raise NTStatusAccessDenied()

    @_winfsp_callback
    def set_security(self, *args: object, **kwargs: object) -> Any:
        raise NTStatusMediaWriteProtected()

    def _delete(self, file_context: object, file_name: str) -> None:
        if isinstance(file_context, _DirHandle):
            self._run_write(self._tree.delete_directory(file_name))
        else:
            self._run_write(self._tree.unlink_path(file_name))
