"""Append-only write path for the mount: spool a new file, upload it on close.

WinFsp delivers a file as ``create`` + N ``write`` calls + ``cleanup``. Only
*freshly created* files reach here — existing items are read-only — so we buffer
the incoming bytes to a spool (memory first, spilling to a temp file past a
threshold) and call the single sanctioned write surface,
:meth:`UploadService.upload_to_folder`, exactly once on finalise. That resolves
the folder's bound channel and issues the lone ``send_file``.
"""

from __future__ import annotations

import os
import tempfile
import threading
from typing import BinaryIO, Protocol, cast

from ..services.upload_service import FileTooLargeError, StorageLimitExceededError, UploadService
from .activity import enter_upload, leave_upload, note_write

_SPOOL_MAX_MEMORY = 8 * 1024 * 1024  # keep small uploads in RAM, spill larger to a temp file


class _Uploader(Protocol):
    async def upload_to_folder(
        self, folder_id: int, stream: BinaryIO, file_name: str, size: int
    ) -> object: ...


class SpoolWriter:
    """Buffer one new file's bytes, then upload them once into its folder."""

    def __init__(
        self,
        uploader: _Uploader,
        folder_id: int,
        file_name: str,
        *,
        max_file_size: int | None = None,
        storage_limit_bytes: int = 0,
        storage_used_bytes: int = 0,
    ) -> None:
        self._uploader = uploader
        self._folder_id = folder_id
        self._file_name = file_name
        self._max_file_size = max_file_size
        self._storage_limit_bytes = max(0, storage_limit_bytes)
        self._storage_used_bytes = max(0, storage_used_bytes)
        self._lock = threading.Lock()
        # Long-lived across create/write/cleanup; closed in finalize/discard.
        self._spool = tempfile.SpooledTemporaryFile(max_size=_SPOOL_MAX_MEMORY)  # noqa: SIM115
        self._size = 0
        self._finalized = False
        self._discarded = False
        self._uploading = False

    @property
    def size(self) -> int:
        with self._lock:
            return self._size

    def _check_open(self) -> None:
        if self._finalized or self._discarded or self._spool.closed:
            raise OSError("SpoolWriter is closed")

    def _check_capacity(self, target_size: int) -> None:
        if self._max_file_size is not None and target_size > self._max_file_size:
            raise FileTooLargeError(target_size, self._max_file_size)
        if (
            self._storage_limit_bytes > 0
            and self._storage_used_bytes + target_size > self._storage_limit_bytes
        ):
            raise StorageLimitExceededError(
                target_size, self._storage_used_bytes, self._storage_limit_bytes
            )

    def write(
        self, data: bytes, offset: int, write_to_end_of_file: bool, constrained_io: bool = False
    ) -> int:
        if offset < 0 and not write_to_end_of_file:
            raise ValueError("offset must be non-negative")
        note_write()
        with self._lock:
            self._check_open()
            if write_to_end_of_file:
                offset = self._size
            if constrained_io:
                # Cached/paging writes must not extend the file: clamp to the logical
                # size set by ``set_size`` (mirrors winfspy memfs ``constrained_write``).
                if offset >= self._size:
                    return 0
                data = data[: self._size - offset]
            end = offset + len(data)
            new_size = max(self._size, end)
            self._check_capacity(new_size)
            if end > _SPOOL_MAX_MEMORY:
                self._spool.rollover()
            self._spool.seek(offset)
            self._spool.write(data)
            self._size = new_size
            return len(data)

    def set_size(self, size: int, allocation: bool) -> None:
        """Apply a WinFsp ``set_file_size`` request.

        Explorer's cached copy sets the destination size up front, then fills it
        with constrained writes that land *within* it — so the logical size must
        be tracked or the spool stays empty. An allocation-size hint grows or
        shrinks capacity (and shrinks logical size if cut below it); ``finalize``
        trims any remaining padding back to the logical size before uploading.
        """
        if size < 0:
            raise ValueError("size must be non-negative")
        note_write()
        with self._lock:
            self._check_open()
            self._check_capacity(size)
            self._spool.seek(0, os.SEEK_END)
            current = self._spool.tell()
            if size > current:
                if size > _SPOOL_MAX_MEMORY:
                    # Rolls over to disk before extending (avoids multi-GiB RAM spike).
                    self._spool.truncate(size)
                else:
                    self._spool.seek(size - 1)
                    self._spool.write(b"\x00")
            elif size < current:
                self._spool.truncate(size)
            if allocation:
                self._size = min(self._size, size)
                return
            self._size = size

    def truncate(self) -> None:
        note_write()
        with self._lock:
            self._check_open()
            self._spool.seek(0)
            self._spool.truncate()
            self._size = 0

    async def finalize(self) -> None:
        with self._lock:
            if self._finalized or self._discarded:
                return
            self._finalized = True
            self._uploading = True
            # Strip any allocation padding so exactly the logical content is sent.
            self._spool.truncate(self._size)
            self._spool.seek(0)
            size = self._size
            spool = self._spool
        enter_upload()
        try:
            if isinstance(self._uploader, UploadService):
                await self._uploader.upload_to_folder(
                    self._folder_id,
                    cast(BinaryIO, spool),
                    self._file_name,
                    size,
                    source="mount",
                )
            else:
                await self._uploader.upload_to_folder(
                    self._folder_id, cast(BinaryIO, spool), self._file_name, size
                )
        finally:
            leave_upload()
            with self._lock:
                self._uploading = False
            if not spool.closed:
                spool.close()

    def discard(self) -> None:
        with self._lock:
            self._discarded = True
            if self._uploading:
                return  # finalize()'s finally closes the spool once upload ends
            spool = self._spool
        if not spool.closed:
            spool.close()
