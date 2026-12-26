"""Repository layer — thin async data-access objects."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import cast

from sqlalchemy import CursorResult, delete, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    CachedMessage,
    FolderItem,
    ItemTag,
    Setting,
    SmartView,
    SyncOp,
    SyncTombstone,
    VirtualFolder,
)

# Keeps single-column IN (...) clauses below SQLite's 999-variable ceiling.
_IN_CHUNK_SIZE = 500


class VirtualFolderRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create(
        self,
        name: str,
        parent_id: int | None = None,
        icon: str | None = None,
        sort_order: int = 0,
        *,
        color: str | None = None,
        upload_chat_id: int | None = None,
        last_hlc: str | None = None,
    ) -> VirtualFolder:
        folder = VirtualFolder(
            name=name,
            parent_id=parent_id,
            icon=icon,
            sort_order=sort_order,
            color=color,
            upload_chat_id=upload_chat_id,
            last_hlc=last_hlc,
        )
        self._s.add(folder)
        await self._s.flush()
        return folder

    async def get(self, folder_id: int) -> VirtualFolder | None:
        return await self._s.get(VirtualFolder, folder_id)

    async def list_by_ids(self, folder_ids: Sequence[int]) -> list[VirtualFolder]:
        unique = list(dict.fromkeys(folder_ids))
        if not unique:
            return []
        found: list[VirtualFolder] = []
        for i in range(0, len(unique), _IN_CHUNK_SIZE):
            chunk = unique[i : i + _IN_CHUNK_SIZE]
            stmt = select(VirtualFolder).where(VirtualFolder.id.in_(chunk))
            found.extend((await self._s.scalars(stmt)).all())
        return found

    async def get_by_uid(self, uid: str) -> VirtualFolder | None:
        stmt = select(VirtualFolder).where(VirtualFolder.uid == uid)
        return (await self._s.scalars(stmt)).first()

    async def set_last_hlc(self, folder_id: int, hlc: str) -> None:
        stmt = update(VirtualFolder).where(VirtualFolder.id == folder_id).values(last_hlc=hlc)
        await self._s.execute(stmt)

    async def list_children(self, parent_id: int | None) -> Sequence[VirtualFolder]:
        stmt = (
            select(VirtualFolder)
            .where(VirtualFolder.parent_id.is_(parent_id))
            .order_by(VirtualFolder.sort_order, VirtualFolder.name)
        )
        return (await self._s.scalars(stmt)).all()

    async def list_all(self) -> Sequence[VirtualFolder]:
        stmt = select(VirtualFolder).order_by(
            VirtualFolder.parent_id.is_(None).desc(),
            VirtualFolder.sort_order,
            VirtualFolder.name,
        )
        return (await self._s.scalars(stmt)).all()

    async def rename(self, folder_id: int, new_name: str) -> bool:
        stmt = update(VirtualFolder).where(VirtualFolder.id == folder_id).values(name=new_name)
        result = cast("CursorResult[object]", await self._s.execute(stmt))
        return result.rowcount > 0

    async def set_parent(self, folder_id: int, parent_id: int | None, sort_order: int = 0) -> bool:
        stmt = (
            update(VirtualFolder)
            .where(VirtualFolder.id == folder_id)
            .values(parent_id=parent_id, sort_order=sort_order)
        )
        result = cast("CursorResult[object]", await self._s.execute(stmt))
        return result.rowcount > 0

    async def reorder_siblings(self, parent_id: int | None, ordered_ids: Sequence[int]) -> int:
        """Reparent each listed folder under `parent_id` and assign it a
        sequential sort_order matching its position. Returns rows updated."""
        updated = 0
        for index, folder_id in enumerate(ordered_ids):
            stmt = (
                update(VirtualFolder)
                .where(VirtualFolder.id == folder_id)
                .values(parent_id=parent_id, sort_order=index)
            )
            result = cast("CursorResult[object]", await self._s.execute(stmt))
            updated += result.rowcount
        return updated

    async def set_upload_chat(self, folder_id: int, chat_id: int | None) -> bool:
        stmt = (
            update(VirtualFolder)
            .where(VirtualFolder.id == folder_id)
            .values(upload_chat_id=chat_id)
        )
        result = cast("CursorResult[object]", await self._s.execute(stmt))
        return result.rowcount > 0

    async def set_color(self, folder_id: int, color: str | None) -> bool:
        stmt = update(VirtualFolder).where(VirtualFolder.id == folder_id).values(color=color)
        result = cast("CursorResult[object]", await self._s.execute(stmt))
        return result.rowcount > 0

    async def insert_synced(
        self,
        *,
        uid: str,
        parent_id: int | None,
        name: str,
        sort_order: int,
        icon: str | None,
        color: str | None,
        upload_chat_id: int | None,
        last_hlc: str,
    ) -> VirtualFolder:
        """Create a folder from a remote sync op, preserving its global uid."""
        folder = VirtualFolder(
            uid=uid,
            parent_id=parent_id,
            name=name,
            sort_order=sort_order,
            icon=icon,
            color=color,
            upload_chat_id=upload_chat_id,
            last_hlc=last_hlc,
        )
        self._s.add(folder)
        await self._s.flush()
        return folder

    async def update_synced(
        self,
        folder_id: int,
        *,
        parent_id: int | None,
        name: str,
        sort_order: int,
        icon: str | None,
        color: str | None,
        upload_chat_id: int | None,
        last_hlc: str,
    ) -> None:
        """Overwrite a folder's fields from a remote sync op (last-writer-wins)."""
        stmt = (
            update(VirtualFolder)
            .where(VirtualFolder.id == folder_id)
            .values(
                parent_id=parent_id,
                name=name,
                sort_order=sort_order,
                icon=icon,
                color=color,
                upload_chat_id=upload_chat_id,
                last_hlc=last_hlc,
            )
        )
        await self._s.execute(stmt)

    async def delete(self, folder_id: int) -> bool:
        stmt = delete(VirtualFolder).where(VirtualFolder.id == folder_id)
        result = cast("CursorResult[object]", await self._s.execute(stmt))
        return result.rowcount > 0

    async def delete_all(self) -> None:
        # Break any corrupted parent cycles before deleting so self-FK checks stay clean.
        await self._s.execute(update(VirtualFolder).values(parent_id=None))
        await self._s.execute(delete(VirtualFolder))


class FolderItemRepo:
    _REF_CHUNK_SIZE = 400  # 2 bind vars per (chat_id, message_id) + folder_id < 999

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def link(self, folder_id: int, chat_id: int, message_id: int) -> FolderItem:
        item = FolderItem(folder_id=folder_id, chat_id=chat_id, message_id=message_id)
        self._s.add(item)
        await self._s.flush()
        return item

    async def link_many(self, rows: Sequence[tuple[int, int, int, str | None]]) -> list[FolderItem]:
        if not rows:
            return []
        items = [
            FolderItem(folder_id=fid, chat_id=cid, message_id=mid, last_hlc=hlc)
            for fid, cid, mid, hlc in rows
        ]
        self._s.add_all(items)
        await self._s.flush()
        return items

    async def get_existing_refs(
        self, folder_id: int, refs: Sequence[tuple[int, int]]
    ) -> set[tuple[int, int]]:
        unique = list(dict.fromkeys(refs))
        if not unique:
            return set()
        found: set[tuple[int, int]] = set()
        for i in range(0, len(unique), self._REF_CHUNK_SIZE):
            chunk = unique[i : i + self._REF_CHUNK_SIZE]
            stmt = select(FolderItem.chat_id, FolderItem.message_id).where(
                FolderItem.folder_id == folder_id,
                tuple_(FolderItem.chat_id, FolderItem.message_id).in_(chunk),
            )
            for chat_id, message_id in (await self._s.execute(stmt)).all():
                found.add((int(chat_id), int(message_id)))
        return found

    async def unlink_many_by_refs(
        self, folder_id: int, refs: Sequence[tuple[int, int]]
    ) -> list[tuple[int, int]]:
        unique = list(dict.fromkeys(refs))
        if not unique:
            return []
        existing = await self.get_existing_refs(folder_id, unique)
        removed = [ref for ref in unique if ref in existing]
        for i in range(0, len(removed), self._REF_CHUNK_SIZE):
            chunk = removed[i : i + self._REF_CHUNK_SIZE]
            stmt = delete(FolderItem).where(
                FolderItem.folder_id == folder_id,
                tuple_(FolderItem.chat_id, FolderItem.message_id).in_(chunk),
            )
            await self._s.execute(stmt)
        return removed

    async def unlink(self, item_id: int) -> bool:
        stmt = delete(FolderItem).where(FolderItem.id == item_id)
        result = cast("CursorResult[object]", await self._s.execute(stmt))
        return result.rowcount > 0

    async def unlink_by_ref(self, folder_id: int, chat_id: int, message_id: int) -> bool:
        stmt = delete(FolderItem).where(
            FolderItem.folder_id == folder_id,
            FolderItem.chat_id == chat_id,
            FolderItem.message_id == message_id,
        )
        result = cast("CursorResult[object]", await self._s.execute(stmt))
        return result.rowcount > 0

    async def delete_by_folders(self, folder_ids: Sequence[int]) -> list[tuple[int, int, int]]:
        """Unlink every item in the given folders. Returns the removed
        (folder_id, chat_id, message_id) refs so the action can be undone."""
        unique = list(dict.fromkeys(folder_ids))
        if not unique:
            return []
        refs: list[tuple[int, int, int]] = []
        for i in range(0, len(unique), _IN_CHUNK_SIZE):
            chunk = unique[i : i + _IN_CHUNK_SIZE]
            rows = (
                await self._s.scalars(select(FolderItem).where(FolderItem.folder_id.in_(chunk)))
            ).all()
            if rows:
                refs.extend((r.folder_id, r.chat_id, r.message_id) for r in rows)
                await self._s.execute(delete(FolderItem).where(FolderItem.folder_id.in_(chunk)))
        return refs

    async def get_by_ref(self, folder_id: int, chat_id: int, message_id: int) -> FolderItem | None:
        stmt = select(FolderItem).where(
            FolderItem.folder_id == folder_id,
            FolderItem.chat_id == chat_id,
            FolderItem.message_id == message_id,
        )
        return (await self._s.scalars(stmt)).first()

    async def set_last_hlc(self, item_id: int, hlc: str) -> None:
        stmt = update(FolderItem).where(FolderItem.id == item_id).values(last_hlc=hlc)
        await self._s.execute(stmt)

    async def list_by_folder(self, folder_id: int) -> Sequence[FolderItem]:
        stmt = (
            select(FolderItem)
            .where(FolderItem.folder_id == folder_id)
            .order_by(FolderItem.added_at.desc(), FolderItem.id.desc())
        )
        return (await self._s.scalars(stmt)).all()

    async def list_by_folders(self, folder_ids: Sequence[int]) -> list[FolderItem]:
        unique = list(dict.fromkeys(folder_ids))
        if not unique:
            return []
        found: list[FolderItem] = []
        for i in range(0, len(unique), _IN_CHUNK_SIZE):
            chunk = unique[i : i + _IN_CHUNK_SIZE]
            stmt = (
                select(FolderItem)
                .where(FolderItem.folder_id.in_(chunk))
                .order_by(FolderItem.added_at.desc(), FolderItem.id.desc())
            )
            found.extend((await self._s.scalars(stmt)).all())
        return found

    async def list_all(self) -> Sequence[FolderItem]:
        stmt = select(FolderItem).order_by(FolderItem.added_at.desc(), FolderItem.id.desc())
        return (await self._s.scalars(stmt)).all()


class CachedMessageRepo:
    _CHUNK_SIZE = 400  # 2 bind vars per (chat_id, message_id) stays under SQLite's 999 cap

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def upsert(self, payload: CachedMessage) -> CachedMessage:
        stmt = select(CachedMessage).where(
            CachedMessage.chat_id == payload.chat_id,
            CachedMessage.message_id == payload.message_id,
        )
        existing = (await self._s.scalars(stmt)).first()
        if existing is None:
            self._s.add(payload)
            await self._s.flush()
            return payload
        for attr in ("mime", "file_name", "size", "date", "thumb_path", "preview_json"):
            value = getattr(payload, attr)
            if value is not None:
                setattr(existing, attr, value)
        existing.cached_at = payload.cached_at or datetime.now(UTC)
        await self._s.flush()
        return existing

    async def get(self, chat_id: int, message_id: int) -> CachedMessage | None:
        stmt = select(CachedMessage).where(
            CachedMessage.chat_id == chat_id,
            CachedMessage.message_id == message_id,
        )
        return (await self._s.scalars(stmt)).first()

    async def get_many(
        self, refs: Sequence[tuple[int, int]]
    ) -> dict[tuple[int, int], CachedMessage]:
        unique = list(dict.fromkeys(refs))
        if not unique:
            return {}
        found: dict[tuple[int, int], CachedMessage] = {}
        for i in range(0, len(unique), self._CHUNK_SIZE):
            chunk = unique[i : i + self._CHUNK_SIZE]
            stmt = select(CachedMessage).where(
                tuple_(CachedMessage.chat_id, CachedMessage.message_id).in_(chunk)
            )
            for row in (await self._s.scalars(stmt)).all():
                found[(row.chat_id, row.message_id)] = row
        return found

    async def upsert_many(self, payloads: Sequence[CachedMessage]) -> None:
        if not payloads:
            return
        by_key = {(p.chat_id, p.message_id): p for p in payloads}
        existing = await self.get_many(list(by_key))
        now = datetime.now(UTC)
        for key, payload in by_key.items():
            row = existing.get(key)
            if row is None:
                self._s.add(payload)
                continue
            row.mime = payload.mime
            row.file_name = payload.file_name
            row.size = payload.size
            row.date = payload.date
            row.preview_json = payload.preview_json
            if payload.thumb_path is not None:
                row.thumb_path = payload.thumb_path
            row.cached_at = payload.cached_at or now
        await self._s.flush()

    async def delete_ref(self, chat_id: int, message_id: int) -> bool:
        stmt = delete(CachedMessage).where(
            CachedMessage.chat_id == chat_id,
            CachedMessage.message_id == message_id,
        )
        result = cast("CursorResult[object]", await self._s.execute(stmt))
        return result.rowcount > 0

    async def delete_many(self, refs: Sequence[tuple[int, int]]) -> int:
        unique = list(dict.fromkeys(refs))
        if not unique:
            return 0
        removed = 0
        for i in range(0, len(unique), self._CHUNK_SIZE):
            chunk = unique[i : i + self._CHUNK_SIZE]
            stmt = delete(CachedMessage).where(
                tuple_(CachedMessage.chat_id, CachedMessage.message_id).in_(chunk)
            )
            result = cast("CursorResult[object]", await self._s.execute(stmt))
            removed += result.rowcount
        return removed

    async def clear(self) -> None:
        await self._s.execute(delete(CachedMessage))


class SettingRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, key: str, default: str | None = None) -> str | None:
        row = await self._s.get(Setting, key)
        return row.value if row else default

    async def get_many(self, keys: Sequence[str]) -> dict[str, Setting]:
        unique = list(dict.fromkeys(keys))
        if not unique:
            return {}
        stmt = select(Setting).where(Setting.key.in_(unique))
        return {row.key: row for row in (await self._s.scalars(stmt)).all()}

    async def set(self, key: str, value: str) -> None:
        row = await self._s.get(Setting, key)
        if row is None:
            self._s.add(Setting(key=key, value=value))
        else:
            row.value = value
        await self._s.flush()

    async def set_loaded(self, loaded: dict[str, Setting], key: str, value: str) -> None:
        row = loaded.get(key)
        if row is None:
            row = Setting(key=key, value=value)
            self._s.add(row)
            loaded[key] = row
        else:
            row.value = value
        await self._s.flush()

    async def delete(self, key: str) -> bool:
        stmt = delete(Setting).where(Setting.key == key)
        result = cast("CursorResult[object]", await self._s.execute(stmt))
        return result.rowcount > 0


class SyncOpRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def append(self, op_id: str, hlc: str, op_type: str, payload: str) -> None:
        self._s.add(SyncOp(op_id=op_id, hlc=hlc, op_type=op_type, payload=payload))
        await self._s.flush()

    async def append_many(self, ops: Sequence[tuple[str, str, str, str]]) -> None:
        if not ops:
            return
        self._s.add_all(
            [
                SyncOp(op_id=op_id, hlc=hlc, op_type=op_type, payload=payload)
                for op_id, hlc, op_type, payload in ops
            ]
        )
        await self._s.flush()

    async def count_pending(self) -> int:
        stmt = select(func.count()).select_from(SyncOp)
        return int((await self._s.scalar(stmt)) or 0)

    async def list_pending(self) -> Sequence[SyncOp]:
        stmt = select(SyncOp).order_by(SyncOp.id)
        return (await self._s.scalars(stmt)).all()

    async def delete_ids(self, ids: Sequence[int]) -> None:
        unique = list(dict.fromkeys(ids))
        if not unique:
            return
        for i in range(0, len(unique), _IN_CHUNK_SIZE):
            chunk = unique[i : i + _IN_CHUNK_SIZE]
            await self._s.execute(delete(SyncOp).where(SyncOp.id.in_(chunk)))

    async def clear(self) -> None:
        await self._s.execute(delete(SyncOp))


class SyncTombstoneRepo:
    _CHUNK_SIZE = 400  # 2 bind vars per (kind, ref) stays under SQLite's 999 cap

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, kind: str, ref: str) -> SyncTombstone | None:
        stmt = select(SyncTombstone).where(SyncTombstone.kind == kind, SyncTombstone.ref == ref)
        return (await self._s.scalars(stmt)).first()

    async def list_all(self) -> Sequence[SyncTombstone]:
        stmt = select(SyncTombstone).order_by(SyncTombstone.id)
        return (await self._s.scalars(stmt)).all()

    async def upsert(self, kind: str, ref: str, hlc: str) -> None:
        """Record (or raise) a tombstone's hlc; keeps the latest stamp."""
        existing = await self.get(kind, ref)
        if existing is None:
            self._s.add(SyncTombstone(kind=kind, ref=ref, hlc=hlc))
        elif hlc > existing.hlc:
            existing.hlc = hlc
        await self._s.flush()

    async def upsert_many(self, entries: Sequence[tuple[str, str, str]]) -> None:
        """Batch-record tombstones, keeping the latest hlc per (kind, ref)."""
        if not entries:
            return
        by_key: dict[tuple[str, str], str] = {}
        for kind, ref, hlc in entries:
            prev = by_key.get((kind, ref))
            if prev is None or hlc > prev:
                by_key[(kind, ref)] = hlc
        keys = list(by_key)
        existing: dict[tuple[str, str], SyncTombstone] = {}
        for i in range(0, len(keys), self._CHUNK_SIZE):
            chunk = keys[i : i + self._CHUNK_SIZE]
            stmt = select(SyncTombstone).where(
                tuple_(SyncTombstone.kind, SyncTombstone.ref).in_(chunk)
            )
            for row in (await self._s.scalars(stmt)).all():
                existing[(row.kind, row.ref)] = row
        to_add: list[SyncTombstone] = []
        for (kind, ref), hlc in by_key.items():
            existing_row = existing.get((kind, ref))
            if existing_row is None:
                to_add.append(SyncTombstone(kind=kind, ref=ref, hlc=hlc))
            elif hlc > existing_row.hlc:
                existing_row.hlc = hlc
        if to_add:
            self._s.add_all(to_add)
        await self._s.flush()

    async def delete(self, kind: str, ref: str) -> None:
        await self._s.execute(
            delete(SyncTombstone).where(SyncTombstone.kind == kind, SyncTombstone.ref == ref)
        )

    async def clear(self) -> None:
        await self._s.execute(delete(SyncTombstone))


class ItemTagRepo:
    _CHUNK_SIZE = 300  # 3 bind vars per (chat_id, message_id, tag) stays below 999

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def list_all(self) -> Sequence[ItemTag]:
        stmt = select(ItemTag).order_by(ItemTag.tag, ItemTag.chat_id, ItemTag.message_id)
        return (await self._s.scalars(stmt)).all()

    async def list_counts(self) -> list[tuple[str, int]]:
        stmt = (
            select(ItemTag.tag, func.count(ItemTag.id)).group_by(ItemTag.tag).order_by(ItemTag.tag)
        )
        return [(str(tag), int(cnt)) for tag, cnt in (await self._s.execute(stmt)).all()]

    async def get_by_ref(self, chat_id: int, message_id: int, tag: str) -> ItemTag | None:
        stmt = select(ItemTag).where(
            ItemTag.chat_id == chat_id,
            ItemTag.message_id == message_id,
            ItemTag.tag == tag,
        )
        return (await self._s.scalars(stmt)).first()

    async def get_existing_triples(
        self, triples: Sequence[tuple[int, int, str]]
    ) -> set[tuple[int, int, str]]:
        unique = list(dict.fromkeys(triples))
        if not unique:
            return set()
        found: set[tuple[int, int, str]] = set()
        for i in range(0, len(unique), self._CHUNK_SIZE):
            chunk = unique[i : i + self._CHUNK_SIZE]
            stmt = select(ItemTag.chat_id, ItemTag.message_id, ItemTag.tag).where(
                tuple_(ItemTag.chat_id, ItemTag.message_id, ItemTag.tag).in_(chunk)
            )
            for chat_id, message_id, tag in (await self._s.execute(stmt)).all():
                found.add((int(chat_id), int(message_id), str(tag)))
        return found

    async def add_many(self, rows: Sequence[tuple[int, int, str, str | None]]) -> list[ItemTag]:
        if not rows:
            return []
        items = [
            ItemTag(chat_id=cid, message_id=mid, tag=tag, last_hlc=hlc)
            for cid, mid, tag, hlc in rows
        ]
        self._s.add_all(items)
        await self._s.flush()
        return items

    async def remove_triples(
        self, triples: Sequence[tuple[int, int, str]]
    ) -> list[tuple[int, int, str]]:
        unique = list(dict.fromkeys(triples))
        if not unique:
            return []
        existing = await self.get_existing_triples(unique)
        removed = [t for t in unique if t in existing]
        for i in range(0, len(removed), self._CHUNK_SIZE):
            chunk = removed[i : i + self._CHUNK_SIZE]
            stmt = delete(ItemTag).where(
                tuple_(ItemTag.chat_id, ItemTag.message_id, ItemTag.tag).in_(chunk)
            )
            await self._s.execute(stmt)
        return removed

    async def set_last_hlc(self, row_id: int, hlc: str) -> None:
        await self._s.execute(update(ItemTag).where(ItemTag.id == row_id).values(last_hlc=hlc))

    async def delete_all(self) -> None:
        await self._s.execute(delete(ItemTag))


class SmartViewRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def list_all(self) -> Sequence[SmartView]:
        stmt = select(SmartView).order_by(SmartView.sort_order, SmartView.name, SmartView.id)
        return (await self._s.scalars(stmt)).all()

    async def get(self, view_id: int) -> SmartView | None:
        return await self._s.get(SmartView, view_id)

    async def get_by_uid(self, uid: str) -> SmartView | None:
        stmt = select(SmartView).where(SmartView.uid == uid)
        return (await self._s.scalars(stmt)).first()

    async def create(
        self,
        *,
        name: str,
        query: str = "",
        kind: str | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
        tags_json: str = "[]",
        sort_order: int = 0,
        color: str | None = None,
        uid: str | None = None,
        last_hlc: str | None = None,
    ) -> SmartView:
        row = SmartView(
            name=name,
            query=query,
            kind=kind,
            min_size=min_size,
            max_size=max_size,
            tags_json=tags_json,
            sort_order=sort_order,
            color=color,
            last_hlc=last_hlc,
        )
        if uid is not None:
            row.uid = uid
        self._s.add(row)
        await self._s.flush()
        return row

    async def update_synced(
        self,
        view_id: int,
        *,
        name: str,
        query: str,
        kind: str | None,
        min_size: int | None,
        max_size: int | None,
        tags_json: str,
        sort_order: int,
        color: str | None,
        last_hlc: str,
    ) -> None:
        await self._s.execute(
            update(SmartView)
            .where(SmartView.id == view_id)
            .values(
                name=name,
                query=query,
                kind=kind,
                min_size=min_size,
                max_size=max_size,
                tags_json=tags_json,
                sort_order=sort_order,
                color=color,
                last_hlc=last_hlc,
            )
        )

    async def delete(self, view_id: int) -> bool:
        result = cast(
            "CursorResult[object]",
            await self._s.execute(delete(SmartView).where(SmartView.id == view_id)),
        )
        return result.rowcount > 0

    async def delete_all(self) -> None:
        await self._s.execute(delete(SmartView))
