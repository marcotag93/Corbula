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
from typing import BinaryIO, Protocol, cast

_SPOOL_MAX_MEMORY = 8 * 1024 * 1024  # keep small uploads in RAM, spill larger to a temp file


class _Uploader(Protocol):
    async def upload_to_folder(
        self, folder_id: int, stream: BinaryIO, file_name: str, size: int
    ) -> object: ...


class SpoolWriter:
    """Buffer one new file's bytes, then upload them once into its folder."""

    def __init__(self, uploader: _Uploader, folder_id: int, file_name: str) -> None:
        self._uploader = uploader
        self._folder_id = folder_id
        self._file_name = file_name
        # Long-lived across create/write/cleanup; closed in finalize/discard.
        self._spool = tempfile.SpooledTemporaryFile(max_size=_SPOOL_MAX_MEMORY)  # noqa: SIM115
        self._size = 0
        self._finalized = False

    @property
    def size(self) -> int:
        return self._size

    def write(
        self, data: bytes, offset: int, write_to_end_of_file: bool, constrained_io: bool = False
    ) -> int:
        if write_to_end_of_file:
            offset = self._size
        if constrained_io:
            # Cached/paging writes must not extend the file: clamp to the logical
            # size set by ``set_size`` (mirrors winfspy memfs ``constrained_write``).
            if offset >= self._size:
                return 0
            data = data[: self._size - offset]
        self._spool.seek(offset)
        self._spool.write(data)
        self._size = max(self._size, offset + len(data))
        return len(data)

    def set_size(self, size: int, allocation: bool) -> None:
        """Apply a WinFsp ``set_file_size`` request.

        Explorer's cached copy sets the destination size up front, then fills it
        with constrained writes that land *within* it — so the logical size must
        be tracked or the spool stays empty. An allocation-size hint only grows
        the spool's capacity; ``finalize`` trims any padding back to the logical
        size before uploading.
        """
        self._spool.seek(0, os.SEEK_END)
        current = self._spool.tell()
        if size > current:
            self._spool.seek(size - 1)
            self._spool.write(b"\x00")  # zero-extend so writes have room
        if allocation:
            return  # capacity hint only; logical size unchanged
        if size < current:
            self._spool.seek(size)
            self._spool.truncate()
        self._size = size

    def truncate(self) -> None:
        self._spool.seek(0)
        self._spool.truncate()
        self._size = 0

    async def finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        # Strip any allocation padding so exactly the logical content is sent.
        self._spool.truncate(self._size)
        self._spool.seek(0)
        try:
            await self._uploader.upload_to_folder(
                self._folder_id, cast(BinaryIO, self._spool), self._file_name, self._size
            )
        finally:
            self._spool.close()

    def discard(self) -> None:
        if not self._spool.closed:
            self._spool.close()
