"""Virtual folder operations.

These never touch Telegram. A "move" is just an insert / delete on the
`folder_items` table; the underlying message remains where it was.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import FolderItem, VirtualFolder
from ..db.repositories import FolderItemRepo, SettingRepo, VirtualFolderRepo
from ..db.session import Database, get_database
from . import revision, sync_log


@dataclass(slots=True, frozen=True)
class FolderDTO:
    id: int
    parent_id: int | None
    name: str
    icon: str | None
    sort_order: int
    upload_chat_id: int | None = None
    color: str | None = None


def _to_dto(folder: VirtualFolder) -> FolderDTO:
    return FolderDTO(
        id=folder.id,
        parent_id=folder.parent_id,
        name=folder.name,
        icon=folder.icon,
        sort_order=folder.sort_order,
        upload_chat_id=folder.upload_chat_id,
        color=folder.color,
    )


@dataclass(slots=True, frozen=True)
class FolderItemDTO:
    id: int
    folder_id: int
    chat_id: int
    message_id: int


@dataclass(slots=True, frozen=True)
class RemovedItemDTO:
    folder_id: int
    chat_id: int
    message_id: int


@dataclass(slots=True, frozen=True)
class SnapshotFolderDTO:
    id: int
    parent_id: int | None
    name: str
    icon: str | None
    sort_order: int
    upload_chat_id: int | None
    color: str | None


@dataclass(slots=True, frozen=True)
class FolderSnapshotDTO:
    """A folder subtree (folders + item links) captured for delete undo."""

    root_id: int
    folders: list[SnapshotFolderDTO]
    items: list[RemovedItemDTO]


@dataclass(slots=True, frozen=True)
class LibraryExportDTO:
    """A portable backup of folders + item links (whole library or a subtree)."""

    folders: list[SnapshotFolderDTO]
    items: list[RemovedItemDTO]


class FolderService:
    def __init__(self, db: Database | None = None) -> None:
        self._db = db or get_database()

    async def _sync_on(self, session: AsyncSession) -> bool:
        """Whether to queue sync ops for this mutation (cheap settings lookup)."""
        return (await SettingRepo(session).get(sync_log.ENABLED_KEY)) == "1"

    async def create_folder(
        self, name: str, parent_id: int | None = None, icon: str | None = None
    ) -> FolderDTO:
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            folder = await repo.create(name=name, parent_id=parent_id, icon=icon)
            dto = _to_dto(folder)
            if await self._sync_on(session):
                await sync_log.record_folder_upsert(session, folder)
        revision.bump()
        return dto

    async def list_folders(self) -> list[FolderDTO]:
        async with self._db.session() as session:
            folders = await VirtualFolderRepo(session).list_all()
            return [_to_dto(f) for f in folders]

    async def rename_folder(self, folder_id: int, new_name: str) -> bool:
        async with self._db.session() as session:
            ok = await VirtualFolderRepo(session).rename(folder_id, new_name)
            if ok and await self._sync_on(session):
                await sync_log.record_folder_upsert_by_id(session, folder_id)
        if ok:
            revision.bump()
        return ok

    async def delete_folder(self, folder_id: int) -> bool:
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            record = await self._sync_on(session)
            uids = await self._subtree_uids(repo, folder_id) if record else []
            ok = await repo.delete(folder_id)
            if ok and record:
                await sync_log.record_folder_deletes(session, uids)
        if ok:
            revision.bump()
        return ok

    async def _subtree_uids(self, repo: VirtualFolderRepo, root_id: int) -> list[str]:
        """uids of a folder and all its descendants (captured before a delete)."""
        all_folders = list(await repo.list_all())
        children: dict[int | None, list[VirtualFolder]] = {}
        for folder in all_folders:
            children.setdefault(folder.parent_id, []).append(folder)
        uids: list[str] = []
        stack = [f for f in all_folders if f.id == root_id]
        while stack:
            current = stack.pop()
            if current.uid:
                uids.append(current.uid)
            stack.extend(children.get(current.id, []))
        return uids

    async def move_folder(
        self, folder_id: int, new_parent_id: int | None, sort_order: int = 0
    ) -> bool:
        """Reparent a folder. Returns False if it would create a cycle or the
        folder / target does not exist."""
        if new_parent_id == folder_id:
            return False
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            if await repo.get(folder_id) is None:
                return False
            if new_parent_id is not None:
                cursor: VirtualFolder | None = await repo.get(new_parent_id)
                if cursor is None:
                    return False
                while cursor is not None:
                    if cursor.id == folder_id:
                        return False
                    cursor = (
                        await repo.get(cursor.parent_id) if cursor.parent_id is not None else None
                    )
            ok = await repo.set_parent(folder_id, new_parent_id, sort_order)
            if ok and await self._sync_on(session):
                await sync_log.record_folder_upsert_by_id(session, folder_id)
        if ok:
            revision.bump()
        return ok

    async def reorder_folders(self, parent_id: int | None, ordered_ids: list[int]) -> bool:
        """Renumber a sibling group: each listed folder is reparented under
        `parent_id` and given a sequential sort_order. Rejects a duplicate,
        missing folder, missing target, or a move that would nest a folder
        inside its own subtree."""
        if not ordered_ids:
            return False
        moving = set(ordered_ids)
        if len(moving) != len(ordered_ids):
            return False
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            if parent_id is not None:
                cursor: VirtualFolder | None = await repo.get(parent_id)
                if cursor is None:
                    return False
                while cursor is not None:
                    if cursor.id in moving:
                        return False
                    cursor = (
                        await repo.get(cursor.parent_id) if cursor.parent_id is not None else None
                    )
            for folder_id in ordered_ids:
                if await repo.get(folder_id) is None:
                    return False
            updated = await repo.reorder_siblings(parent_id, ordered_ids)
            if updated and await self._sync_on(session):
                for folder_id in ordered_ids:
                    await sync_log.record_folder_upsert_by_id(session, folder_id)
        if updated:
            revision.bump()
        return updated > 0

    async def set_upload_channel(self, folder_id: int, chat_id: int | None) -> bool:
        async with self._db.session() as session:
            ok = await VirtualFolderRepo(session).set_upload_chat(folder_id, chat_id)
            if ok and await self._sync_on(session):
                await sync_log.record_folder_upsert_by_id(session, folder_id)
        if ok:
            revision.bump()
        return ok

    async def set_color(self, folder_id: int, color: str | None) -> bool:
        async with self._db.session() as session:
            ok = await VirtualFolderRepo(session).set_color(folder_id, color)
            if ok and await self._sync_on(session):
                await sync_log.record_folder_upsert_by_id(session, folder_id)
        if ok:
            revision.bump()
        return ok

    async def clear_folder_contents(self, folder_id: int) -> list[RemovedItemDTO] | None:
        """Unlink every item from a folder and its descendants, keeping the
        folders. Returns the removed refs (for undo), or None if missing."""
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            if await repo.get(folder_id) is None:
                return None
            children: dict[int | None, list[int]] = {}
            for folder in await repo.list_all():
                children.setdefault(folder.parent_id, []).append(folder.id)
            target_ids: list[int] = []
            stack = [folder_id]
            while stack:
                current = stack.pop()
                target_ids.append(current)
                stack.extend(children.get(current, []))
            refs = await FolderItemRepo(session).delete_by_folders(target_ids)
            if refs and await self._sync_on(session):
                uid_by_id = {f.id: f.uid for f in await repo.list_all()}
                for fid, chat_id, message_id in refs:
                    uid = uid_by_id.get(fid)
                    if uid:
                        await sync_log.record_unlink(session, uid, chat_id, message_id)
        if refs:
            revision.bump()
        return [RemovedItemDTO(folder_id=f, chat_id=c, message_id=m) for f, c, m in refs]

    async def snapshot_folder(self, folder_id: int) -> FolderSnapshotDTO | None:
        """Capture a folder subtree (folders + item links) so a delete can be
        undone by restoring it. Returns None if the folder is missing."""
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            if await repo.get(folder_id) is None:
                return None
            all_folders = list(await repo.list_all())
            children: dict[int | None, list[int]] = {}
            for folder in all_folders:
                children.setdefault(folder.parent_id, []).append(folder.id)
            subtree_ids: list[int] = []
            stack = [folder_id]
            while stack:
                current = stack.pop()
                subtree_ids.append(current)
                stack.extend(children.get(current, []))
            subtree = {f.id for f in all_folders} & set(subtree_ids)
            folders = [
                SnapshotFolderDTO(
                    id=f.id,
                    parent_id=f.parent_id,
                    name=f.name,
                    icon=f.icon,
                    sort_order=f.sort_order,
                    upload_chat_id=f.upload_chat_id,
                    color=f.color,
                )
                for f in all_folders
                if f.id in subtree
            ]
            item_repo = FolderItemRepo(session)
            items: list[RemovedItemDTO] = []
            for fid in subtree:
                for it in await item_repo.list_by_folder(fid):
                    items.append(
                        RemovedItemDTO(folder_id=fid, chat_id=it.chat_id, message_id=it.message_id)
                    )
            return FolderSnapshotDTO(root_id=folder_id, folders=folders, items=items)

    async def restore_folder(self, snapshot: FolderSnapshotDTO) -> FolderSnapshotDTO | None:
        """Recreate a previously captured subtree. Folder ids change, so the
        freshly-built snapshot (with new ids) is returned for further undo/redo."""
        by_id = {f.id: f for f in snapshot.folders}
        if snapshot.root_id not in by_id:
            return None
        children: dict[int, list[int]] = {}
        for f in snapshot.folders:
            if f.id != snapshot.root_id and f.parent_id is not None:
                children.setdefault(f.parent_id, []).append(f.id)
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            record = await self._sync_on(session)
            id_map: dict[int, int] = {}
            order = [snapshot.root_id]
            cursor = 0
            while cursor < len(order):
                old_id = order[cursor]
                cursor += 1
                order.extend(children.get(old_id, []))
            for old_id in order:
                src = by_id[old_id]
                new_parent: int | None
                if old_id == snapshot.root_id or src.parent_id is None:
                    new_parent = src.parent_id
                else:
                    new_parent = id_map[src.parent_id]
                created = await repo.create(
                    name=src.name,
                    parent_id=new_parent,
                    icon=src.icon,
                    sort_order=src.sort_order,
                )
                if src.color is not None:
                    await repo.set_color(created.id, src.color)
                if src.upload_chat_id is not None:
                    await repo.set_upload_chat(created.id, src.upload_chat_id)
                id_map[old_id] = created.id
                if record:
                    await sync_log.record_folder_upsert_by_id(session, created.id)
            await self._restore_items(session, repo, snapshot.items, id_map, record)
            new_root = id_map[snapshot.root_id]
        revision.bump()
        return await self.snapshot_folder(new_root)

    async def _restore_items(
        self,
        session: AsyncSession,
        repo: VirtualFolderRepo,
        items: list[RemovedItemDTO],
        id_map: dict[int, int],
        record: bool,
    ) -> None:
        item_repo = FolderItemRepo(session)
        for it in items:
            folder_id = id_map[it.folder_id]
            item = await item_repo.link(
                folder_id=folder_id, chat_id=it.chat_id, message_id=it.message_id
            )
            if not record:
                continue
            folder = await repo.get(folder_id)
            if folder and folder.uid:
                await sync_log.record_link(session, folder.uid, it.chat_id, it.message_id, item.id)

    async def export_library(self) -> LibraryExportDTO:
        """Capture every folder + item link for a portable backup."""
        async with self._db.session() as session:
            all_folders = list(await VirtualFolderRepo(session).list_all())
            folders = [
                SnapshotFolderDTO(
                    id=f.id,
                    parent_id=f.parent_id,
                    name=f.name,
                    icon=f.icon,
                    sort_order=f.sort_order,
                    upload_chat_id=f.upload_chat_id,
                    color=f.color,
                )
                for f in all_folders
            ]
            item_repo = FolderItemRepo(session)
            items: list[RemovedItemDTO] = []
            for f in all_folders:
                for it in await item_repo.list_by_folder(f.id):
                    items.append(
                        RemovedItemDTO(folder_id=f.id, chat_id=it.chat_id, message_id=it.message_id)
                    )
            return LibraryExportDTO(folders=folders, items=items)

    async def export_subtree(self, folder_id: int) -> LibraryExportDTO | None:
        """Capture a single folder subtree + its links. None if missing."""
        snap = await self.snapshot_folder(folder_id)
        if snap is None:
            return None
        return LibraryExportDTO(folders=snap.folders, items=snap.items)

    async def import_library(self, export: LibraryExportDTO) -> tuple[int, int]:
        """Recreate folders + links from a portable export, always as new rows.

        Folder ids are remapped; a folder whose parent is absent from the export
        (e.g. a subtree export) is created at the root. Returns
        ``(folders_created, items_linked)``.
        """
        by_id = {f.id: f for f in export.folders}
        present = set(by_id)
        children: dict[int, list[int]] = {}
        order: list[int] = []
        for f in export.folders:
            if f.parent_id is None or f.parent_id not in present:
                order.append(f.id)
            else:
                children.setdefault(f.parent_id, []).append(f.id)
        cursor = 0
        while cursor < len(order):
            order.extend(children.get(order[cursor], []))
            cursor += 1
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            id_map: dict[int, int] = {}
            for old_id in order:
                src = by_id[old_id]
                new_parent = id_map.get(src.parent_id) if src.parent_id in present else None
                created = await repo.create(
                    name=src.name,
                    parent_id=new_parent,
                    icon=src.icon,
                    sort_order=src.sort_order,
                )
                if src.color is not None:
                    await repo.set_color(created.id, src.color)
                if src.upload_chat_id is not None:
                    await repo.set_upload_chat(created.id, src.upload_chat_id)
                id_map[old_id] = created.id
            item_repo = FolderItemRepo(session)
            seen: set[tuple[int, int, int]] = set()
            linked = 0
            for it in export.items:
                target = id_map.get(it.folder_id)
                if target is None:
                    continue
                key = (target, it.chat_id, it.message_id)
                if key in seen:
                    continue
                seen.add(key)
                await item_repo.link(folder_id=target, chat_id=it.chat_id, message_id=it.message_id)
                linked += 1
        if id_map or linked:
            revision.bump()
        return len(id_map), linked

    async def resolve_upload_channel(self, folder_id: int) -> int | None:
        """Effective upload channel: this folder's, else the nearest ancestor's."""
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            cursor: VirtualFolder | None = await repo.get(folder_id)
            while cursor is not None:
                if cursor.upload_chat_id is not None:
                    return cursor.upload_chat_id
                cursor = await repo.get(cursor.parent_id) if cursor.parent_id is not None else None
        return None

    async def link_message(
        self, folder_id: int, chat_id: int, message_id: int
    ) -> FolderItemDTO | None:
        async with self._db.session() as session:
            try:
                item = await FolderItemRepo(session).link(
                    folder_id=folder_id, chat_id=chat_id, message_id=message_id
                )
            except IntegrityError:
                await session.rollback()
                return None
            dto = FolderItemDTO(
                id=item.id,
                folder_id=item.folder_id,
                chat_id=item.chat_id,
                message_id=item.message_id,
            )
            if await self._sync_on(session):
                folder = await VirtualFolderRepo(session).get(folder_id)
                if folder and folder.uid:
                    await sync_log.record_link(session, folder.uid, chat_id, message_id, item.id)
        revision.bump()
        return dto

    async def unlink_message(self, item_id: int) -> bool:
        async with self._db.session() as session:
            record = await self._sync_on(session)
            ref: tuple[str, int, int] | None = None
            if record:
                item = await session.get(FolderItem, item_id)
                if item is not None:
                    folder = await VirtualFolderRepo(session).get(item.folder_id)
                    if folder and folder.uid:
                        ref = (folder.uid, item.chat_id, item.message_id)
            ok = await FolderItemRepo(session).unlink(item_id)
            if ok and ref is not None:
                await sync_log.record_unlink(session, *ref)
        if ok:
            revision.bump()
        return ok

    async def unlink_message_by_ref(self, folder_id: int, chat_id: int, message_id: int) -> bool:
        async with self._db.session() as session:
            ok = await FolderItemRepo(session).unlink_by_ref(
                folder_id=folder_id, chat_id=chat_id, message_id=message_id
            )
            if ok and await self._sync_on(session):
                folder = await VirtualFolderRepo(session).get(folder_id)
                if folder and folder.uid:
                    await sync_log.record_unlink(session, folder.uid, chat_id, message_id)
        if ok:
            revision.bump()
        return ok

    async def list_items(self, folder_id: int) -> list[FolderItemDTO]:
        async with self._db.session() as session:
            items = await FolderItemRepo(session).list_by_folder(folder_id)
            return [
                FolderItemDTO(
                    id=i.id,
                    folder_id=i.folder_id,
                    chat_id=i.chat_id,
                    message_id=i.message_id,
                )
                for i in items
            ]
