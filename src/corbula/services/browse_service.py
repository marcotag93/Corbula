"""Unified browsing — chats, messages, virtual folders."""

from __future__ import annotations

import asyncio
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..telegram.readers import (
    ChatNotAllowedError,
    DialogInfo,
    MessageInfo,
    MessagePage,
    TelegramReader,
)
from . import revision, sync_log
from .folder_service import FolderDTO, FolderItemDTO, FolderService
from .tag_service import TagService

# Revision-invalidated cache over the resolved bookmark library so keystroke
# searches answer from RAM with zero SQLite or Telegram round-trips.
_LIBRARY_TTL = 300.0


@dataclass(slots=True, frozen=True)
class FolderListing:
    folder_id: int
    items: list[MessageInfo]
    missing: list[FolderItemDTO]


@dataclass(slots=True, frozen=True)
class FolderStatsDTO:
    folder_id: int
    count: int
    bytes: int


@dataclass(slots=True, frozen=True)
class LibraryHit:
    """A bookmarked or tagged message plus the folder(s) and tag(s) attached to it."""

    message: MessageInfo
    folder_ids: list[int]
    tags: list[str] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class _IndexedHit:
    hit: LibraryHit
    kind: str
    size: int
    tags: frozenset[str]
    name_norm: str
    haystack: str


@dataclass(slots=True, frozen=True)
class _LibrarySnapshot:
    entries: list[_IndexedHit]
    stats: list[FolderStatsDTO]


def _normalize_search(text: str) -> str:
    lowered = text.lower()
    if not lowered.isascii():
        decomposed = unicodedata.normalize("NFKD", lowered)
        lowered = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return lowered


def _folder_path_terms(folders: Sequence[FolderDTO]) -> dict[int, str]:
    """Map each folder id to its normalized ancestor + own folder names."""
    by_id: dict[int, tuple[int | None, str]] = {}
    for folder in folders:
        fid = int(folder.id)
        parent_id = getattr(folder, "parent_id", None)
        name = getattr(folder, "name", "") or ""
        by_id[fid] = (parent_id, _normalize_search(name))
    cache: dict[int, str] = {}
    for fid in by_id:
        parts: list[str] = []
        visited: set[int] = set()
        cur: int | None = fid
        while cur is not None and cur not in visited:
            visited.add(cur)
            entry = by_id.get(cur)
            if entry is None:
                break
            parent_id, name = entry
            if name:
                parts.append(name)
            cur = parent_id
        cache[fid] = " ".join(reversed(parts))
    return cache


def _media_kind(mime: str | None) -> str:
    m = (mime or "").lower()
    if m.startswith("image/"):
        return "image"
    if m.startswith("video/"):
        return "video"
    if m.startswith("audio/"):
        return "audio"
    return "doc"


def _parse_kind_filter(kinds: list[str] | None) -> set[str] | None:
    if not kinds:
        return None
    cleaned = {v for k in kinds if (v := k.strip().lower())}
    return cleaned or None


def _parse_tag_filter(tags: list[str] | None) -> tuple[bool, set[str] | None]:
    if not tags:
        return True, None
    normalized: set[str] = set()
    for raw_tag in tags:
        if not raw_tag or not raw_tag.strip():
            continue
        try:
            normalized.add(sync_log.normalize_tag(raw_tag))
        except ValueError:
            return False, None
    return True, (normalized or None)


def _rank_token_hits(
    entries: Sequence[_IndexedHit],
    tokens: Sequence[str],
    kind_set: set[str] | None,
    min_size: int | None,
    max_size: int | None,
    tag_set: set[str] | None,
    limit: int,
) -> list[LibraryHit]:
    first_tok = tokens[0]
    prefix_hits: list[LibraryHit] = []
    name_hits: list[LibraryHit] = []
    other_hits: list[LibraryHit] = []
    for entry in entries:
        if not _matches_facets(entry, kind_set, min_size, max_size, tag_set):
            continue
        if not all(tok in entry.haystack for tok in tokens):
            continue
        if all(tok in entry.name_norm for tok in tokens):
            if entry.name_norm.startswith(first_tok):
                prefix_hits.append(entry.hit)
            else:
                name_hits.append(entry.hit)
        else:
            other_hits.append(entry.hit)
    return (prefix_hits + name_hits + other_hits)[:limit]


def _matches_facets(
    entry: _IndexedHit,
    kind_set: set[str] | None,
    min_size: int | None,
    max_size: int | None,
    tag_set: set[str] | None = None,
) -> bool:
    if kind_set is not None and entry.kind not in kind_set:
        return False
    if min_size is not None and entry.size < min_size:
        return False
    if max_size is not None and entry.size > max_size:
        return False
    return tag_set is None or tag_set.issubset(entry.tags)


class BrowseService:
    def __init__(
        self,
        reader: TelegramReader | None = None,
        folders: FolderService | None = None,
        tags: TagService | None = None,
    ) -> None:
        self._reader = reader or TelegramReader()
        self._folders = folders or FolderService()
        self._tags = tags
        self._snapshot_cache: _LibrarySnapshot | None = None
        self._snapshot_cached_at = 0.0
        self._snapshot_revision = -1
        self._cache_epoch = 0
        self._library_lock = asyncio.Lock()

    def clear_cache(self) -> None:
        self._cache_epoch += 1
        self._snapshot_cache = None
        self._snapshot_cached_at = 0.0
        self._snapshot_revision = -1
        self._reader.clear_cache()

    async def list_chats(self, limit: int = 200, force_refresh: bool = False) -> list[DialogInfo]:
        return await self._reader.list_dialogs(
            limit=limit, owned_channels_only=True, force_refresh=force_refresh
        )

    async def get_saved_messages(self) -> DialogInfo | None:
        return await self._reader.get_saved_messages()

    async def list_chat_page(
        self,
        chat_id: int,
        offset_id: int = 0,
        limit: int = 50,
        media_only: bool = True,
        search: str | None = None,
    ) -> MessagePage:
        if not await self._reader.is_allowed_chat(chat_id):
            raise ChatNotAllowedError("Chat is not an owned channel or Saved Messages")
        return await self._reader.list_chat_page(
            chat_id=chat_id,
            offset_id=offset_id,
            limit=limit,
            media_only=media_only,
            search=search,
        )

    async def _resolve_many(
        self, refs: Sequence[tuple[int, int]], *, force_refresh: bool = False
    ) -> dict[tuple[int, int], MessageInfo]:
        unique = list(dict.fromkeys(refs))
        if not unique:
            return {}
        batch_fn = getattr(self._reader, "resolve_messages", None)
        if callable(batch_fn):
            if force_refresh:
                return dict(await batch_fn(unique, force_refresh=True))
            return dict(await batch_fn(unique))
        resolved: dict[tuple[int, int], MessageInfo] = {}
        for chat_id, message_id in unique:
            info = await self._reader.resolve_message(chat_id, message_id)
            if info is not None:
                resolved[(chat_id, message_id)] = info
        return resolved

    async def _items_by_folder(
        self,
    ) -> tuple[list[FolderDTO], dict[int, list[FolderItemDTO]]]:
        folders = list(await self._folders.list_folders())
        folder_ids = [int(f.id) for f in folders]
        by_folder: dict[int, list[FolderItemDTO]] = {fid: [] for fid in folder_ids}
        list_all = getattr(self._folders, "list_all_items", None)
        if callable(list_all):
            for item in await list_all():
                bucket = by_folder.get(item.folder_id)
                if bucket is not None:
                    bucket.append(item)
            return folders, by_folder
        for fid in folder_ids:
            by_folder[fid] = list(await self._folders.list_items(fid))
        return folders, by_folder

    async def list_folder_contents(
        self, folder_id: int, *, force_refresh: bool = False
    ) -> FolderListing:
        items = await self._folders.list_items(folder_id)
        resolved_map = await self._resolve_many(
            [(item.chat_id, item.message_id) for item in items],
            force_refresh=force_refresh,
        )
        if force_refresh:
            async with self._library_lock:
                self._cache_epoch += 1
                self._snapshot_cache = None
                self._snapshot_cached_at = 0.0
                self._snapshot_revision = -1
        resolved: list[MessageInfo] = []
        missing: list[FolderItemDTO] = []
        for item in items:
            info = resolved_map.get((item.chat_id, item.message_id))
            if info is None:
                missing.append(item)
            else:
                resolved.append(info)
        return FolderListing(folder_id=folder_id, items=resolved, missing=missing)

    async def _snapshot(self) -> _LibrarySnapshot:
        """Build and cache the pre-indexed bookmark library + per-folder stats.

        Shared by Home ``folder_stats()`` and ``search_library()`` so loading
        Home warms instant in-memory search with zero extra SQLite/Telegram work.
        """
        rev = revision.current()
        if (
            self._snapshot_cache is not None
            and self._snapshot_revision == rev
            and time.monotonic() - self._snapshot_cached_at < _LIBRARY_TTL
        ):
            return self._snapshot_cache
        async with self._library_lock:
            rev = revision.current()
            epoch = self._cache_epoch
            if (
                self._snapshot_cache is not None
                and self._snapshot_revision == rev
                and time.monotonic() - self._snapshot_cached_at < _LIBRARY_TTL
            ):
                return self._snapshot_cache
            folders, by_folder = await self._items_by_folder()
            folder_ids = list(dict.fromkeys(int(f.id) for f in folders))
            folder_paths = _folder_path_terms(folders)
            refs_by_folder: dict[int, list[tuple[int, int]]] = {}
            folders_by_ref: dict[tuple[int, int], list[int]] = {}
            for fid in folder_ids:
                unique_refs = list(
                    dict.fromkeys((item.chat_id, item.message_id) for item in by_folder[fid])
                )
                refs_by_folder[fid] = unique_refs
                for key in unique_refs:
                    folders_by_ref.setdefault(key, []).append(fid)
            tags_by_ref = await self._tags.tags_map() if self._tags is not None else {}
            all_refs = list(dict.fromkeys([*folders_by_ref, *tags_by_ref]))
            resolved_map = await self._resolve_many(all_refs)

            stats: list[FolderStatsDTO] = []
            for fid in folder_ids:
                count = 0
                total_bytes = 0
                for key in refs_by_folder[fid]:
                    info = resolved_map.get(key)
                    if info is not None:
                        count += 1
                        total_bytes += info.size or 0
                stats.append(FolderStatsDTO(folder_id=fid, count=count, bytes=total_bytes))

            entries: list[_IndexedHit] = []
            for key in all_refs:
                info = resolved_map.get(key)
                if info is None:
                    continue
                fids = folders_by_ref.get(key, [])
                item_tags = tags_by_ref.get(key, [])
                name_norm = _normalize_search(info.file_name or "")
                text_norm = _normalize_search(info.text or "")
                mime_norm = (info.mime_type or "").lower()
                path_terms = " ".join(folder_paths[fid] for fid in fids if folder_paths.get(fid))
                tag_terms = _normalize_search(" ".join(f"{t} #{t}" for t in item_tags))
                haystack = f"{name_norm} {text_norm} {mime_norm} {path_terms} {tag_terms}"
                entries.append(
                    _IndexedHit(
                        hit=LibraryHit(message=info, folder_ids=fids, tags=item_tags),
                        kind=_media_kind(info.mime_type),
                        size=info.size or 0,
                        tags=frozenset(item_tags),
                        name_norm=name_norm,
                        haystack=haystack,
                    )
                )
            entries.sort(key=lambda e: e.hit.message.date_iso or "", reverse=True)
            snap = _LibrarySnapshot(entries=entries, stats=stats)
            if self._cache_epoch == epoch and revision.current() == rev:
                self._snapshot_cache = snap
                self._snapshot_revision = rev
                self._snapshot_cached_at = time.monotonic()
            return snap

    async def folder_stats(self) -> list[FolderStatsDTO]:
        """Item count and total bytes per folder using one batched resolution pass."""
        return list((await self._snapshot()).stats)

    async def search_library(
        self,
        query: str = "",
        kinds: list[str] | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
        tags: list[str] | None = None,
        limit: int = 200,
    ) -> list[LibraryHit]:
        """Search bookmarked/tagged media across the whole library.

        Local-only and read-only — scans the pre-normalized in-memory index in
        O(N) without sorting or querying Telegram.
        """
        if limit <= 0 or (min_size is not None and max_size is not None and min_size > max_size):
            return []
        ok_tags, tag_set = _parse_tag_filter(tags)
        if not ok_tags:
            return []
        tokens = _normalize_search(query).split()
        kind_set = _parse_kind_filter(kinds)
        entries = (await self._snapshot()).entries

        if not tokens:
            out: list[LibraryHit] = []
            for entry in entries:
                if _matches_facets(entry, kind_set, min_size, max_size, tag_set):
                    out.append(entry.hit)
                    if len(out) >= limit:
                        break
            return out

        return _rank_token_hits(entries, tokens, kind_set, min_size, max_size, tag_set, limit)
