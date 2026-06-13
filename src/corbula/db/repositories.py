"""Repository layer — thin async data-access objects."""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    CachedMessage,
    FolderItem,
    PinnedOverride,
    Setting,
    SyncOp,
    SyncTombstone,
    VirtualFolder,
)


class VirtualFolderRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create(
        self,
        name: str,
        parent_id: int | None = None,
        icon: str | None = None,
        sort_order: int = 0,
    ) -> VirtualFolder:
        folder = VirtualFolder(name=name, parent_id=parent_id, icon=icon, sort_order=sort_order)
        self._s.add(folder)
        await self._s.flush()
        return folder

    async def get(self, folder_id: int) -> VirtualFolder | None:
        return await self._s.get(VirtualFolder, folder_id)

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


class FolderItemRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def link(self, folder_id: int, chat_id: int, message_id: int) -> FolderItem:
        item = FolderItem(folder_id=folder_id, chat_id=chat_id, message_id=message_id)
        self._s.add(item)
        await self._s.flush()
        return item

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
        if not folder_ids:
            return []
        rows = (
            await self._s.scalars(select(FolderItem).where(FolderItem.folder_id.in_(folder_ids)))
        ).all()
        refs = [(r.folder_id, r.chat_id, r.message_id) for r in rows]
        if refs:
            await self._s.execute(delete(FolderItem).where(FolderItem.folder_id.in_(folder_ids)))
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
            .order_by(FolderItem.added_at.desc())
        )
        return (await self._s.scalars(stmt)).all()


class PinnedOverrideRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def upsert(
        self,
        chat_id: int,
        message_id: int,
        *,
        hidden: bool | None = None,
        custom_label: str | None = None,
        sort_order: int | None = None,
    ) -> PinnedOverride:
        stmt = select(PinnedOverride).where(
            PinnedOverride.chat_id == chat_id,
            PinnedOverride.message_id == message_id,
        )
        existing = (await self._s.scalars(stmt)).first()
        if existing is None:
            existing = PinnedOverride(chat_id=chat_id, message_id=message_id)
            self._s.add(existing)
        if hidden is not None:
            existing.hidden = hidden
        if custom_label is not None:
            existing.custom_label = custom_label
        if sort_order is not None:
            existing.sort_order = sort_order
        await self._s.flush()
        return existing

    async def list_for_chat(self, chat_id: int) -> Sequence[PinnedOverride]:
        stmt = select(PinnedOverride).where(PinnedOverride.chat_id == chat_id)
        return (await self._s.scalars(stmt)).all()


class CachedMessageRepo:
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
        await self._s.flush()
        return existing

    async def get(self, chat_id: int, message_id: int) -> CachedMessage | None:
        stmt = select(CachedMessage).where(
            CachedMessage.chat_id == chat_id,
            CachedMessage.message_id == message_id,
        )
        return (await self._s.scalars(stmt)).first()


class SettingRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, key: str, default: str | None = None) -> str | None:
        row = await self._s.get(Setting, key)
        return row.value if row else default

    async def set(self, key: str, value: str) -> None:
        row = await self._s.get(Setting, key)
        if row is None:
            self._s.add(Setting(key=key, value=value))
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

    async def list_pending(self) -> Sequence[SyncOp]:
        stmt = select(SyncOp).order_by(SyncOp.id)
        return (await self._s.scalars(stmt)).all()

    async def delete_ids(self, ids: Sequence[int]) -> None:
        if not ids:
            return
        await self._s.execute(delete(SyncOp).where(SyncOp.id.in_(ids)))

    async def clear(self) -> None:
        await self._s.execute(delete(SyncOp))


class SyncTombstoneRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, kind: str, ref: str) -> SyncTombstone | None:
        stmt = select(SyncTombstone).where(SyncTombstone.kind == kind, SyncTombstone.ref == ref)
        return (await self._s.scalars(stmt)).first()

    async def upsert(self, kind: str, ref: str, hlc: str) -> None:
        """Record (or raise) a tombstone's hlc; keeps the latest stamp."""
        existing = await self.get(kind, ref)
        if existing is None:
            self._s.add(SyncTombstone(kind=kind, ref=ref, hlc=hlc))
        elif hlc > existing.hlc:
            existing.hlc = hlc
        await self._s.flush()

    async def delete(self, kind: str, ref: str) -> None:
        await self._s.execute(
            delete(SyncTombstone).where(SyncTombstone.kind == kind, SyncTombstone.ref == ref)
        )

    async def clear(self) -> None:
        await self._s.execute(delete(SyncTombstone))
