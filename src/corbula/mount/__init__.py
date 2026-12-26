"""Expose the bookmark-folder tree as a native filesystem mount (WinFsp / FUSE).

The mount is a second, append-only frontend over the same services that back the
GUI: virtual folders become directories, linked Telegram messages become files,
reads stream through ``TelegramReader`` exactly like the in-app viewer (so
``cryptg`` speed is preserved), and writes funnel through ``UploadService`` (the
lone ``send_file``). It never exposes raw channels — only the curated
bookmark-folder tree.

The pure logic (``bridge``, ``tree``, ``reader``, ``writer``, ``backend``
selection) carries no native dependency and is unit-tested. ``operations`` and
``manager`` are the thin host glue and import ``winfspy`` lazily, so this
package imports fine without it.
"""

from __future__ import annotations

from .bridge import AsyncBridge, LoopThread
from .reader import DownloadThrottle, PartCache, SequentialReader
from .tree import DirectoryListing, DirEntry, FileEntry, MountTree
from .writer import SpoolWriter

__all__ = [
    "AsyncBridge",
    "DirEntry",
    "DirectoryListing",
    "DownloadThrottle",
    "FileEntry",
    "LoopThread",
    "MountTree",
    "PartCache",
    "SequentialReader",
    "SpoolWriter",
]
