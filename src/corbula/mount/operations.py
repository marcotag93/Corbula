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

import logging
from typing import TYPE_CHECKING, Any

from ..services.upload_service import FileTooLargeError, StorageLimitExceededError
from .notices import record_notice
from .reader import DownloadThrottle, SequentialReader
from .tree import DirEntry, FileEntry, MountTree, is_reserved_path
from .writer import SpoolWriter

if TYPE_CHECKING:
    from ..services.storage_service import StorageService
    from ..services.upload_service import UploadService
    from ..telegram.readers import TelegramReader
    from .bridge import AsyncBridge

logger = logging.getLogger(__name__)

_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_NOT_CONTENT_INDEXED = 0x2000  # keep the Search Indexer (whole-file reads) out
_EPOCH_AS_FILETIME = 11644473600  # seconds between 1601-01-01 and 1970-01-01
_FSP_CLEANUP_DELETE = 0x01  # WinFsp cleanup flag: the handle is closing to delete

# Write callbacks run on WinFsp worker threads and marshal onto the app loop.
_WRITE_OP_TIMEOUT = 30.0  # create / mkdir / unlink / rename / can_delete (DB only)
_UPLOAD_TIMEOUT = 600.0  # finalize: spool upload through Telethon

# The volume is Telegram-backed and effectively unbounded
_VOLUME_CAPACITY = 1 << 50  # 1 PiB

try:  # pragma: no cover - exercised only with WinFsp installed
    from winfspy import CREATE_FILE_CREATE_OPTIONS, BaseFileSystemOperations
    from winfspy.plumbing import (
        NTStatusAccessDenied,
        NTStatusDirectoryNotEmpty,
        NTStatusEndOfFile,
        NTStatusMediaWriteProtected,
        NTStatusObjectNameNotFound,
        SecurityDescriptor,
    )

    _WINFSP_AVAILABLE = True
except ImportError:  # pragma: no cover
    BaseFileSystemOperations = object  # type: ignore[assignment,misc]
    NTStatusAccessDenied = NTStatusEndOfFile = NTStatusObjectNameNotFound = Exception
    NTStatusDirectoryNotEmpty = NTStatusMediaWriteProtected = Exception
    CREATE_FILE_CREATE_OPTIONS = None
    SecurityDescriptor = None  # type: ignore[assignment]
    _WINFSP_AVAILABLE = False


def _filetime(epoch_seconds: float) -> int:
    return int((epoch_seconds + _EPOCH_AS_FILETIME) * 10_000_000)


class _DirHandle:
    __slots__ = ("entry",)

    def __init__(self, entry: DirEntry) -> None:
        self.entry = entry


class _FileHandle:
    __slots__ = ("entry", "reader")

    def __init__(self, entry: FileEntry, reader: SequentialReader) -> None:
        self.entry = entry
        self.reader = reader


class _WriteHandle:
    __slots__ = ("writer",)

    def __init__(self, writer: SpoolWriter) -> None:
        self.writer = writer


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
        self._security = SecurityDescriptor.from_string(
            "O:BAG:BAD:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;WD)"
        )

    # -- volume ---------------------------------------------------------------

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

    def set_volume_label(self, volume_label: str) -> dict[str, Any]:
        raise NTStatusAccessDenied()

    # -- lookup ---------------------------------------------------------------

    def get_security_by_name(self, file_name: str) -> tuple[int, Any, int]:
        entry = self._bridge.run(self._tree.resolve(file_name))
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

    def _dir_info(self) -> dict[str, Any]:
        return {
            "file_attributes": _FILE_ATTRIBUTE_DIRECTORY | _FILE_ATTRIBUTE_NOT_CONTENT_INDEXED,
            "allocation_size": 0,
            "file_size": 0,
            "creation_time": 0,
            "last_access_time": 0,
            "last_write_time": 0,
            "change_time": 0,
            "index_number": 0,
        }

    def _file_info(self, entry: DirEntry | FileEntry) -> dict[str, Any]:
        if isinstance(entry, DirEntry):
            return self._dir_info()
        ft = _filetime(entry.mtime)
        return {
            "file_attributes": _FILE_ATTRIBUTE_NOT_CONTENT_INDEXED,
            "allocation_size": entry.size,
            "file_size": entry.size,
            "creation_time": ft,
            "last_access_time": ft,
            "last_write_time": ft,
            "change_time": ft,
            "index_number": entry.message_id,
        }

    # -- open / close ---------------------------------------------------------

    def open(
        self, file_name: str, create_options: int, granted_access: int
    ) -> _DirHandle | _FileHandle:
        entry = self._bridge.run(self._tree.resolve(file_name))
        if entry is None:
            raise NTStatusObjectNameNotFound()
        if isinstance(entry, DirEntry):
            return _DirHandle(entry)
        stream = self._bridge.run(self._reader.stream_media(entry.chat_id, entry.message_id))
        if stream is None:
            raise NTStatusObjectNameNotFound()
        return _FileHandle(entry, SequentialReader(stream, self._throttle))

    def close(self, file_context: _DirHandle | _FileHandle | _WriteHandle) -> None:
        if isinstance(file_context, _FileHandle):
            self._bridge.run(file_context.reader.close())
        elif isinstance(file_context, _WriteHandle):
            file_context.writer.discard()

    def cleanup(self, file_context: object, file_name: str | None, flags: int) -> None:
        if flags & _FSP_CLEANUP_DELETE:
            if file_name is not None:
                self._delete(file_context, file_name)
        elif isinstance(file_context, _WriteHandle):
            # Last handle closing on a freshly written file: upload it now. A
            # finalize failure (no channel, FloodWait, network) must never escape
            # the callback as an unhandled winfspy exception — log and drop it.
            size = file_context.writer.size
            logger.info("Mount upload: finalizing %r (%d bytes)", file_name, size)
            try:
                self._run_write(file_context.writer.finalize(), timeout=_UPLOAD_TIMEOUT)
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
                logger.info("Mount upload: %r added to the drive", file_name)

    # -- read -----------------------------------------------------------------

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
            "index_number": 0,
        }

    def read(self, file_context: _DirHandle | _FileHandle, offset: int, length: int) -> bytes:
        if not isinstance(file_context, _FileHandle):
            raise NTStatusAccessDenied()
        data = self._bridge.run(file_context.reader.read(offset, length))
        if not data:
            raise NTStatusEndOfFile()
        return data

    def read_directory(
        self, file_context: _DirHandle | _FileHandle, marker: str | None
    ) -> list[dict[str, Any]]:
        if not isinstance(file_context, _DirHandle):
            raise NTStatusAccessDenied()
        listing = self._bridge.run(self._tree.list_folder(file_context.entry.folder_id))
        entries: list[dict[str, Any]] = []
        if file_context.entry.folder_id is not None:  # not root: expose . and ..
            entries.append({"file_name": ".", **self._dir_info()})
            entries.append({"file_name": "..", **self._dir_info()})
        for child in (*listing.dirs, *listing.files):
            entries.append({"file_name": child.name, **self._file_info(child)})
        entries.sort(key=lambda e: e["file_name"])
        if marker is None:
            return entries
        for index, entry in enumerate(entries):
            if entry["file_name"] == marker:
                return entries[index + 1 :]
        return entries

    def get_security(self, file_context: object) -> Any:
        return self._security

    # -- writes (append-only) -------------------------------------------------

    def _run_write(self, coro: Any, timeout: float = _WRITE_OP_TIMEOUT) -> Any:
        # Bounded + cancellable
        return self._bridge.run(coro, timeout=timeout, cancel_on_timeout=True)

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
        if is_reserved_path(file_name):
            raise NTStatusAccessDenied()
        if create_options & CREATE_FILE_CREATE_OPTIONS.FILE_DIRECTORY_FILE:
            entry = self._run_write(self._tree.create_directory(file_name))
            if entry is None:
                raise NTStatusObjectNameNotFound()
            return _DirHandle(entry)
        target = self._run_write(self._tree.upload_target(file_name))
        if target is None:
            # No bound upload channel here (or root/reserved): fail fast before
            # spooling the whole file, instead of blowing up later in finalize.
            self._notify_no_channel(file_name)
            raise NTStatusAccessDenied()
        folder_id, name = target
        logger.info("Mount create: spooling %r into folder %s", name, folder_id)
        return _WriteHandle(SpoolWriter(self._uploader, folder_id, name))

    def _notify_no_channel(self, file_name: str) -> None:
        # Windows can only show a generic "Access denied"; record an actionable
        # message for the GUI to toast. Only for a real destination folder -- skip
        # the drive root and shell junk ($Recycle.Bin etc.).
        if is_reserved_path(file_name):
            return
        parts = [p for p in file_name.replace("/", "\\").split("\\") if p]
        if not parts:
            return
        *ancestors, leaf = parts
        if not ancestors:
            return  # at the drive root, which is not an uploadable folder
        record_notice(
            f"Can't copy '{leaf}' into '{ancestors[-1]}': that folder has no upload "
            "channel. In Corbula, right-click the folder and choose Set upload channel."
        )

    def overwrite(self, file_context: object, *args: object, **kwargs: object) -> None:
        # New file opened with CREATE_ALWAYS: fine. Existing item: read-only.
        if not isinstance(file_context, _WriteHandle):
            raise NTStatusMediaWriteProtected()
        file_context.writer.truncate()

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
        return file_context.writer.write(
            bytes(buffer), offset, write_to_end_of_file, constrained_io
        )

    def set_basic_info(
        self, file_context: object, *args: object, **kwargs: object
    ) -> dict[str, Any]:
        # No-op: attribute/timestamp changes don't persist to Telegram.
        return self.get_file_info(file_context)  # type: ignore[arg-type]

    def set_file_size(self, file_context: object, new_size: int, set_allocation_size: bool) -> None:
        if not isinstance(file_context, _WriteHandle):
            raise NTStatusMediaWriteProtected()
        file_context.writer.set_size(int(new_size), bool(set_allocation_size))

    def flush(self, file_context: object) -> None:
        return None

    def can_delete(self, file_context: object, file_name: str) -> None:
        entry = self._run_write(self._tree.resolve(file_name))
        if entry is None:
            raise NTStatusObjectNameNotFound()
        if isinstance(entry, DirEntry):
            listing = self._run_write(self._tree.list_folder(entry.folder_id))
            if listing.dirs or listing.files:
                raise NTStatusDirectoryNotEmpty()

    def rename(
        self, file_context: object, file_name: str, new_file_name: str, replace_if_exists: bool
    ) -> None:
        if not isinstance(file_context, _DirHandle):
            raise NTStatusAccessDenied()
        if not self._run_write(self._tree.rename_directory(file_name, new_file_name)):
            raise NTStatusAccessDenied()

    def set_security(self, *args: object, **kwargs: object) -> Any:
        raise NTStatusMediaWriteProtected()

    def _delete(self, file_context: object, file_name: str) -> None:
        if isinstance(file_context, _DirHandle):
            self._run_write(self._tree.delete_directory(file_name))
        else:
            self._run_write(self._tree.unlink_path(file_name))
