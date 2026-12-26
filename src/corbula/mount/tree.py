"""Map the virtual bookmark-folder tree onto filesystem paths.

Directories are :class:`VirtualFolder` rows (root = folders with no parent);
files are the messages linked into each folder. Display names are sanitised per
OS (:class:`NamePolicy`) and de-duplicated deterministically within a
directory, so the same listing always resolves the same path back to the same
item.

All listing/resolution here is metadata only — it calls ``resolve_message``
(cheap, cached) and never downloads file bytes, so navigating directories does
not pull media from Telegram.
"""

from __future__ import annotations

import mimetypes
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from ..services import revision as _library_revision
from ..services.folder_service import FolderDTO, FolderItemDTO


class _Folders(Protocol):
    async def list_folders(self) -> list[FolderDTO]: ...
    async def list_items(self, folder_id: int) -> list[FolderItemDTO]: ...
    async def create_folder(
        self, name: str, parent_id: int | None = ..., icon: str | None = ...
    ) -> FolderDTO: ...
    async def rename_folder(self, folder_id: int, new_name: str) -> bool: ...
    async def move_folder(
        self, folder_id: int, new_parent_id: int | None, sort_order: int = ...
    ) -> bool: ...
    async def delete_folder(self, folder_id: int) -> bool: ...
    async def delete_folder_if_empty(self, folder_id: int) -> bool: ...
    async def unlink_message_by_ref(
        self, folder_id: int, chat_id: int, message_id: int
    ) -> bool: ...
    async def resolve_upload_channel(self, folder_id: int) -> int | None: ...


class _Message(Protocol):
    file_name: str | None
    mime_type: str | None
    size: int | None
    date_iso: str


class _Reader(Protocol):
    async def resolve_message(self, chat_id: int, message_id: int) -> _Message | None: ...


_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

# Shell/system artifacts we must refuse to create. Refusing the OS trash
# ($Recycle.Bin / .Trash*) makes the file manager fall back to a permanent
# delete (a plain unlink) instead of recycling.
_WINDOWS_ARTIFACTS = frozenset(
    {
        "system volume information",
        "desktop.ini",
        "thumbs.db",
        "autorun.inf",
        "$recycle.bin",
        "recycler",
        "found.000",
    }
)
_POSIX_ARTIFACTS = frozenset(
    {
        ".ds_store",
        ".spotlight-v100",
        ".fseventsd",
        ".hidden",
        ".temporaryitems",
        ".directory",
    }
)


@dataclass(slots=True, frozen=True)
class NamePolicy:
    """OS naming rules: path separators, illegal characters, refused junk."""

    separator: str
    alt_separators: tuple[str, ...]
    forbidden: str
    min_char: int  # chars below this codepoint are replaced
    strip_trailing: bool  # Windows: names cannot end in space/dot
    reserved_stems: frozenset[str]
    artifacts: frozenset[str]
    artifact_prefixes: tuple[str, ...]
    case_sensitive: bool = False

    def key(self, name: str) -> str:
        return name if self.case_sensitive else name.lower()

    def split(self, path: str) -> list[str]:
        for alt in self.alt_separators:
            path = path.replace(alt, self.separator)
        return [p for p in path.split(self.separator) if p]

    def sanitize(self, name: str, fallback: str) -> str:
        cleaned = "".join(
            "_" if ch in self.forbidden or ord(ch) < self.min_char else ch for ch in name
        )
        if self.strip_trailing:
            cleaned = cleaned.rstrip(" .")
        cleaned = cleaned.strip()
        stem = cleaned.split(".", 1)[0].rstrip(" ").upper()
        if not cleaned or cleaned in {".", ".."} or stem in self.reserved_stems:
            return fallback
        return cleaned

    def is_reserved(self, path: str) -> bool:
        for part in self.split(path):
            low = part.lower()
            if low in self.artifacts or low.startswith(self.artifact_prefixes):
                return True
        return False


WINDOWS_NAMES = NamePolicy(
    separator="\\",
    alt_separators=("/",),
    forbidden='<>:"/\\|?*',
    min_char=32,
    strip_trailing=True,
    reserved_stems=frozenset(_RESERVED),
    artifacts=_WINDOWS_ARTIFACTS,
    artifact_prefixes=("$",),
    case_sensitive=False,
)

POSIX_NAMES = NamePolicy(
    separator="/",
    alt_separators=(),
    forbidden="/",
    min_char=1,  # NUL only; other control chars are legal on POSIX
    strip_trailing=False,
    reserved_stems=frozenset(),
    artifacts=_POSIX_ARTIFACTS,
    artifact_prefixes=(".trash", "._"),  # gvfs/Finder trash + AppleDouble files
    case_sensitive=True,
)

MACOS_NAMES = NamePolicy(
    separator="/",
    alt_separators=(),
    forbidden="/",
    min_char=1,
    strip_trailing=False,
    reserved_stems=frozenset(),
    artifacts=_POSIX_ARTIFACTS,
    artifact_prefixes=(".trash", "._"),
    case_sensitive=False,
)

_ACTIVE = (
    WINDOWS_NAMES
    if sys.platform == "win32"
    else (MACOS_NAMES if sys.platform == "darwin" else POSIX_NAMES)
)


def is_reserved_path(path: str) -> bool:
    """True if any component of ``path`` is shell/system junk (e.g. the OS
    trash or an indexer metadata file) that the mount must never create."""
    return _ACTIVE.is_reserved(path)


@dataclass(slots=True, frozen=True)
class DirEntry:
    name: str
    folder_id: int | None  # None == the mount root


@dataclass(slots=True, frozen=True)
class FileEntry:
    name: str
    chat_id: int
    message_id: int
    size: int
    mtime: float  # epoch seconds
    mime_type: str | None


@dataclass(slots=True, frozen=True)
class DirectoryListing:
    dirs: list[DirEntry] = field(default_factory=list)
    files: list[FileEntry] = field(default_factory=list)


def _split_ext(name: str) -> tuple[str, str]:
    dot = name.rfind(".")
    if dot <= 0:
        return name, ""
    return name[:dot], name[dot:]


def _unique(name: str, used: set[str], *, is_dir: bool, key_fn: Callable[[str], str]) -> str:
    key = key_fn(name)
    if key not in used:
        used.add(key)
        return name
    stem, ext = (name, "") if is_dir else _split_ext(name)
    counter = 2
    while True:
        candidate = f"{stem} ({counter}){ext}"
        cand_key = key_fn(candidate)
        if cand_key not in used:
            used.add(cand_key)
            return candidate
        counter += 1


def _mtime(date_iso: str) -> float:
    try:
        return datetime.fromisoformat(date_iso).timestamp()
    except ValueError:
        return 0.0


def _fallback_file_name(msg: _Message, message_id: int) -> str:
    ext = mimetypes.guess_extension(msg.mime_type or "") or ".bin"
    return f"{message_id}{ext}"


class MountTree:
    """Resolve filesystem paths to bookmark folders / linked messages."""

    def __init__(
        self,
        folders: _Folders,
        reader: _Reader,
        names: NamePolicy | None = None,
        *,
        cache_ttl: float = 0.0,
    ) -> None:
        self._folders = folders
        self._reader = reader
        self._names = names or _ACTIVE
        self._cache_ttl = max(0.0, cache_ttl)
        self._cache_lock = threading.Lock()
        self._folders_cache: tuple[int, float, list[FolderDTO]] | None = None
        self._files_cache: dict[int, tuple[int, float, list[FileEntry]]] = {}

    @property
    def names(self) -> NamePolicy:
        return self._names

    def invalidate_cache(self) -> None:
        """Drop cached folder/item metadata snapshots (thread-safe)."""
        with self._cache_lock:
            self._folders_cache = None
            self._files_cache.clear()

    async def _all_folders(self) -> list[FolderDTO]:
        if self._cache_ttl <= 0:
            return await self._folders.list_folders()
        rev = _library_revision.current()
        now = time.monotonic()
        with self._cache_lock:
            cached = self._folders_cache
            if cached is not None and cached[0] == rev and now - cached[1] < self._cache_ttl:
                return list(cached[2])
        folders = await self._folders.list_folders()
        if _library_revision.current() == rev:
            ts = time.monotonic()
            with self._cache_lock:
                self._folders_cache = (rev, ts, list(folders))
                for fid in [k for k, v in self._files_cache.items() if v[0] != rev]:
                    del self._files_cache[fid]
        return folders

    def _parts(self, path: str) -> list[str]:
        return self._names.split(path)

    @staticmethod
    def _children(folders: list[FolderDTO], parent_id: int | None) -> list[FolderDTO]:
        return [f for f in folders if f.parent_id == parent_id]

    async def _file_entries(self, folder_id: int) -> list[FileEntry]:
        rev = _library_revision.current() if self._cache_ttl > 0 else 0
        if self._cache_ttl > 0:
            now = time.monotonic()
            with self._cache_lock:
                cached = self._files_cache.get(folder_id)
                if cached is not None and cached[0] == rev and now - cached[1] < self._cache_ttl:
                    return list(cached[2])
        entries: list[FileEntry] = []
        # Ascending id order keeps existing deduplicated names stable on new uploads.
        items = sorted(await self._folders.list_items(folder_id), key=lambda item: item.id)
        if not items:
            if self._cache_ttl > 0 and _library_revision.current() == rev:
                with self._cache_lock:
                    self._files_cache[folder_id] = (rev, time.monotonic(), [])
            return entries
        refs = [(item.chat_id, item.message_id) for item in items]
        batch_fn = getattr(self._reader, "resolve_messages", None)
        resolved_map: dict[tuple[int, int], _Message | None]
        if callable(batch_fn):
            resolved_map = dict(await batch_fn(refs))
        else:
            resolved_map = {}
            for chat_id, message_id in dict.fromkeys(refs):
                resolved_map[(chat_id, message_id)] = await self._reader.resolve_message(
                    chat_id, message_id
                )
        for item in items:
            msg = resolved_map.get((item.chat_id, item.message_id))
            if msg is None:
                continue  # message deleted on Telegram -> skip (reported missing in GUI)
            fallback = _fallback_file_name(msg, item.message_id)
            name = self._names.sanitize(msg.file_name, fallback) if msg.file_name else fallback
            entries.append(
                FileEntry(
                    name=name,
                    chat_id=item.chat_id,
                    message_id=item.message_id,
                    size=msg.size or 0,
                    mtime=_mtime(msg.date_iso),
                    mime_type=msg.mime_type,
                )
            )
        if self._cache_ttl > 0 and _library_revision.current() == rev:
            with self._cache_lock:
                self._files_cache[folder_id] = (rev, time.monotonic(), list(entries))
        return entries

    def _dir_entries(
        self, folders: list[FolderDTO], folder_id: int | None, used: set[str]
    ) -> list[DirEntry]:
        return [
            DirEntry(
                name=_unique(
                    self._names.sanitize(f.name, f"folder-{f.id}"),
                    used,
                    is_dir=True,
                    key_fn=self._names.key,
                ),
                folder_id=f.id,
            )
            for f in self._children(folders, folder_id)
        ]

    async def _listing(self, folders: list[FolderDTO], folder_id: int | None) -> DirectoryListing:
        used: set[str] = set()
        dirs = self._dir_entries(folders, folder_id, used)
        files: list[FileEntry] = []
        if folder_id is not None:
            for entry in await self._file_entries(folder_id):
                files.append(
                    FileEntry(
                        name=_unique(entry.name, used, is_dir=False, key_fn=self._names.key),
                        chat_id=entry.chat_id,
                        message_id=entry.message_id,
                        size=entry.size,
                        mtime=entry.mtime,
                        mime_type=entry.mime_type,
                    )
                )
        return DirectoryListing(dirs=dirs, files=files)

    async def list_folder(self, folder_id: int | None) -> DirectoryListing:
        folders = await self._all_folders()
        return await self._listing(folders, folder_id)

    async def list_directory(self, path: str) -> DirectoryListing | None:
        resolved = await self.resolve(path)
        if not isinstance(resolved, DirEntry):
            return None
        return await self.list_folder(resolved.folder_id)

    async def resolve(self, path: str) -> DirEntry | FileEntry | None:
        if self._names.is_reserved(path):
            return None
        parts = self._parts(path)
        if not parts:
            return DirEntry(name="", folder_id=None)

        folders = await self._all_folders()
        resolved: DirEntry | None = None
        current: int | None = None
        for index, part in enumerate(parts):
            part_key = self._names.key(part)
            used: set[str] = set()
            dirs = self._dir_entries(folders, current, used)
            match = next((d for d in dirs if self._names.key(d.name) == part_key), None)
            if match is not None:
                resolved = match
                current = match.folder_id
                continue
            if index == len(parts) - 1 and current is not None:
                for entry in await self._file_entries(current):
                    name = _unique(entry.name, used, is_dir=False, key_fn=self._names.key)
                    if self._names.key(name) == part_key:
                        return FileEntry(
                            name=name,
                            chat_id=entry.chat_id,
                            message_id=entry.message_id,
                            size=entry.size,
                            mtime=entry.mtime,
                            mime_type=entry.mime_type,
                        )
            return None
        return resolved

    # -- writes (append-only) -------------------------------------------------

    async def resolve_parent(self, path: str) -> tuple[DirEntry | None, str]:
        """Return (parent directory, leaf name). Parent is ``None`` if the path
        is the root or its parent does not resolve to a directory."""
        parts = self._parts(path)
        if not parts:
            return None, ""
        parent = await self.resolve(self._names.separator.join(parts[:-1]))
        if isinstance(parent, DirEntry):
            return parent, parts[-1]
        return None, parts[-1]

    async def create_directory(self, path: str) -> DirEntry | None:
        if self._names.is_reserved(path):
            return None
        parent, name = await self.resolve_parent(path)
        if parent is None:
            return None
        # Reuse an existing same-named child (Explorer copy-merge re-creates the
        # destination dir) instead of inserting a duplicate row.
        folders = await self._folders.list_folders()
        name_key = self._names.key(name)
        for entry in self._dir_entries(folders, parent.folder_id, set()):
            if self._names.key(entry.name) == name_key:
                return entry
        folder = await self._folders.create_folder(name=name, parent_id=parent.folder_id)
        self.invalidate_cache()
        return DirEntry(name=name, folder_id=folder.id)

    async def upload_target(self, path: str) -> tuple[int, str] | None:
        """Parent folder id + leaf name for a new file. ``None`` when the parent
        is the root/unresolved, or has no bound upload channel (directly or via an
        ancestor) — a file can only land in a folder that resolves to a channel."""
        if self._names.is_reserved(path):
            return None
        parent, name = await self.resolve_parent(path)
        if parent is None or parent.folder_id is None:
            return None
        if await self._folders.resolve_upload_channel(parent.folder_id) is None:
            return None
        return parent.folder_id, name

    async def unlink_path(self, path: str) -> bool:
        parent, _ = await self.resolve_parent(path)
        target = await self.resolve(path)
        if parent is None or parent.folder_id is None or not isinstance(target, FileEntry):
            return False
        ok = await self._folders.unlink_message_by_ref(
            parent.folder_id, target.chat_id, target.message_id
        )
        if ok:
            self.invalidate_cache()
        return ok

    async def delete_directory(self, path: str) -> bool:
        target = await self.resolve(path)
        if not isinstance(target, DirEntry) or target.folder_id is None:
            return False
        ok = await self._folders.delete_folder_if_empty(target.folder_id)
        if ok:
            self.invalidate_cache()
        return ok

    async def rename_directory(self, old_path: str, new_path: str) -> bool:
        if self._names.is_reserved(new_path):
            return False
        target = await self.resolve(old_path)
        if not isinstance(target, DirEntry) or target.folder_id is None:
            return False
        old_parent, old_name = await self.resolve_parent(old_path)
        new_parent, new_name = await self.resolve_parent(new_path)
        if new_parent is None:
            return False
        old_parent_id = old_parent.folder_id if old_parent is not None else None
        if new_parent.folder_id != old_parent_id:
            if not await self._folders.move_folder(target.folder_id, new_parent.folder_id):
                return False
            self.invalidate_cache()
        if new_name == old_name:
            return True
        ok = await self._folders.rename_folder(target.folder_id, new_name)
        if ok:
            self.invalidate_cache()
        return ok
