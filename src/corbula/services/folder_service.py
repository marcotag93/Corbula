"""Virtual folder operations.

These never touch Telegram. A "move" is just an insert / delete on the
`folder_items` table; the underlying message remains where it was.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import FolderItem, VirtualFolder
from ..db.repositories import FolderItemRepo, SettingRepo, VirtualFolderRepo
from ..db.session import Database, get_database
from . import revision, sync_log


class FolderNotFoundError(LookupError):
    """Raised when a referenced folder or parent folder does not exist."""


class InvalidFolderStructureError(ValueError):
    """Raised when a snapshot/import payload contains duplicate ids, cycles, or orphan refs."""


def _order_snapshot_folders(
    snapshot: FolderSnapshotDTO,
) -> tuple[dict[int, SnapshotFolderDTO], list[int]] | None:
    by_id = {f.id: f for f in snapshot.folders}
    if len(by_id) != len(snapshot.folders):
        raise InvalidFolderStructureError("Duplicate folder ids in snapshot")
    if snapshot.root_id not in by_id:
        return None
    if by_id[snapshot.root_id].parent_id in by_id:
        raise InvalidFolderStructureError("Cycle detected: root parent is inside snapshot")
    children: dict[int, list[int]] = {}
    for f in snapshot.folders:
        if f.id == snapshot.root_id:
            continue
        if f.parent_id is None or f.parent_id not in by_id or f.parent_id == f.id:
            raise InvalidFolderStructureError("Invalid parent reference in snapshot")
        children.setdefault(f.parent_id, []).append(f.id)
    order = _bfs_order([snapshot.root_id], children, "snapshot")
    if len(order) != len(by_id):
        raise InvalidFolderStructureError("Cycle or disconnected folder in snapshot")
    for it in snapshot.items:
        if it.folder_id not in by_id:
            raise InvalidFolderStructureError("Snapshot item references unknown folder")
    return by_id, order


def _order_export_folders(
    export: LibraryExportDTO,
) -> tuple[dict[int, SnapshotFolderDTO], list[int]]:
    by_id = {f.id: f for f in export.folders}
    if len(by_id) != len(export.folders):
        raise InvalidFolderStructureError("Duplicate folder ids in import")
    present = set(by_id)
    children: dict[int, list[int]] = {}
    roots: list[int] = []
    for f in export.folders:
        if f.parent_id == f.id:
            raise InvalidFolderStructureError("Self-referencing folder in import")
        if f.parent_id is None or f.parent_id not in present:
            roots.append(f.id)
        else:
            children.setdefault(f.parent_id, []).append(f.id)
    order = _bfs_order(roots, children, "import")
    if len(order) != len(by_id):
        raise InvalidFolderStructureError("Cycle detected in import")
    return by_id, order


def _bfs_order(roots: list[int], children: dict[int, list[int]], label: str) -> list[int]:
    order = list(roots)
    visited = set(roots)
    cursor = 0
    while cursor < len(order):
        current = order[cursor]
        cursor += 1
        for child_id in children.get(current, []):
            if child_id in visited:
                raise InvalidFolderStructureError(f"Cycle detected in {label}")
            visited.add(child_id)
            order.append(child_id)
    return order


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
    def __init__(
        self,
        db: Database | None = None,
        on_sync_op: Callable[[], None] | None = None,
    ) -> None:
        self._db = db or get_database()
        self._on_sync_op = on_sync_op

    def _notify_sync_op(self) -> None:
        if self._on_sync_op is not None:
            self._on_sync_op()

    async def _sync_on(self, session: AsyncSession) -> bool:
        """Whether to queue sync ops for this mutation (cheap settings lookup)."""
        return (await SettingRepo(session).get(sync_log.ENABLED_KEY)) == "1"

    async def create_folder(
        self, name: str, parent_id: int | None = None, icon: str | None = None
    ) -> FolderDTO:
        recorded = False
        async with self._db.write_session() as session:
            repo = VirtualFolderRepo(session)
            if parent_id is not None and await repo.get(parent_id) is None:
                raise FolderNotFoundError(f"Parent folder {parent_id} not found")
            folder = await repo.create(name=name, parent_id=parent_id, icon=icon)
            dto = _to_dto(folder)
            if await self._sync_on(session):
                await sync_log.record_folder_upsert(session, folder)
                recorded = True
        revision.bump()
        if recorded:
            self._notify_sync_op()
        return dto

    async def list_folders(self) -> list[FolderDTO]:
        async with self._db.session() as session:
            folders = await VirtualFolderRepo(session).list_all()
            return [_to_dto(f) for f in folders]

    async def rename_folder(self, folder_id: int, new_name: str) -> bool:
        recorded = False
        async with self._db.write_session() as session:
            ok = await VirtualFolderRepo(session).rename(folder_id, new_name)
            if ok and await self._sync_on(session):
                await sync_log.record_folder_upsert_by_id(session, folder_id)
                recorded = True
        if ok:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return ok

    async def delete_folder(self, folder_id: int) -> bool:
        recorded = False
        async with self._db.write_session() as session:
            repo = VirtualFolderRepo(session)
            record = await self._sync_on(session)
            uids = await self._subtree_uids(repo, folder_id) if record else []
            ok = await repo.delete(folder_id)
            if ok and record:
                await sync_log.record_folder_deletes(session, uids)
                recorded = bool(uids)
        if ok:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return ok

    async def delete_folder_if_empty(self, folder_id: int) -> bool:
        """Atomically delete ``folder_id`` only if it has no child folders or items."""
        recorded = False
        async with self._db.write_session() as session:
            repo = VirtualFolderRepo(session)
            folder = await repo.get(folder_id)
            if folder is None:
                return False
            if await repo.list_children(folder_id):
                return False
            if await FolderItemRepo(session).list_by_folder(folder_id):
                return False
            record = await self._sync_on(session)
            uid = folder.uid if record else None
            ok = await repo.delete(folder_id)
            if ok and uid:
                await sync_log.record_folder_deletes(session, [uid])
                recorded = True
        if ok:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return ok

    async def _subtree_uids(self, repo: VirtualFolderRepo, root_id: int) -> list[str]:
        """uids of a folder and all its descendants (captured before a delete)."""
        all_folders = list(await repo.list_all())
        children: dict[int | None, list[VirtualFolder]] = {}
        for folder in all_folders:
            children.setdefault(folder.parent_id, []).append(folder)
        uids: list[str] = []
        visited: set[int] = set()
        stack = [f for f in all_folders if f.id == root_id]
        while stack:
            current = stack.pop()
            if current.id in visited:
                continue
            visited.add(current.id)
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
        recorded = False
        async with self._db.write_session() as session:
            repo = VirtualFolderRepo(session)
            if await repo.get(folder_id) is None:
                return False
            if new_parent_id is not None:
                cursor: VirtualFolder | None = await repo.get(new_parent_id)
                if cursor is None:
                    return False
                visited: set[int] = set()
                while cursor is not None:
                    if cursor.id == folder_id or cursor.id in visited:
                        return False
                    visited.add(cursor.id)
                    cursor = (
                        await repo.get(cursor.parent_id) if cursor.parent_id is not None else None
                    )
            ok = await repo.set_parent(folder_id, new_parent_id, sort_order)
            if ok and await self._sync_on(session):
                await sync_log.record_folder_upsert_by_id(session, folder_id)
                recorded = True
        if ok:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return ok

    async def _validate_reorder_parent(
        self, repo: VirtualFolderRepo, parent_id: int | None, moving: set[int]
    ) -> tuple[bool, dict[int, str | None]]:
        if parent_id is None:
            return True, {}
        cursor: VirtualFolder | None = await repo.get(parent_id)
        if cursor is None:
            return False, {}
        parent_uid_by_id: dict[int, str | None] = {parent_id: cursor.uid}
        visited: set[int] = set()
        while cursor is not None:
            if cursor.id in moving or cursor.id in visited:
                return False, {}
            visited.add(cursor.id)
            cursor = await repo.get(cursor.parent_id) if cursor.parent_id is not None else None
        return True, parent_uid_by_id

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
        recorded = False
        async with self._db.write_session() as session:
            repo = VirtualFolderRepo(session)
            valid_parent, parent_uid_by_id = await self._validate_reorder_parent(
                repo, parent_id, moving
            )
            if not valid_parent:
                return False
            existing_by_id = {f.id: f for f in await repo.list_by_ids(ordered_ids)}
            if len(existing_by_id) != len(ordered_ids):
                return False
            record = await self._sync_on(session)
            hlcs = await sync_log.advance_hlc_batch(session, len(ordered_ids)) if record else None
            ordered_folders: list[VirtualFolder] = []
            for index, folder_id in enumerate(ordered_ids):
                folder = existing_by_id[folder_id]
                folder.parent_id = parent_id
                folder.sort_order = index
                if hlcs is not None:
                    folder.last_hlc = hlcs[index]
                ordered_folders.append(folder)
            if record:
                await sync_log.record_folder_upserts(
                    session, ordered_folders, parent_uid_by_id=parent_uid_by_id, hlcs=hlcs
                )
                recorded = True
            else:
                await session.flush()
            updated = len(ordered_folders)
        if updated:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return updated > 0

    async def set_upload_channel(self, folder_id: int, chat_id: int | None) -> bool:
        recorded = False
        async with self._db.write_session() as session:
            ok = await VirtualFolderRepo(session).set_upload_chat(folder_id, chat_id)
            if ok and await self._sync_on(session):
                await sync_log.record_folder_upsert_by_id(session, folder_id)
                recorded = True
        if ok:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return ok

    async def set_color(self, folder_id: int, color: str | None) -> bool:
        recorded = False
        async with self._db.write_session() as session:
            ok = await VirtualFolderRepo(session).set_color(folder_id, color)
            if ok and await self._sync_on(session):
                await sync_log.record_folder_upsert_by_id(session, folder_id)
                recorded = True
        if ok:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return ok

    async def clear_folder_contents(self, folder_id: int) -> list[RemovedItemDTO] | None:
        """Unlink every item from a folder and its descendants, keeping the
        folders. Returns the removed refs (for undo), or None if missing."""
        recorded = False
        async with self._db.write_session() as session:
            repo = VirtualFolderRepo(session)
            all_folders = list(await repo.list_all())
            uid_by_id = {f.id: f.uid for f in all_folders}
            if folder_id not in uid_by_id:
                return None
            children: dict[int | None, list[int]] = {}
            for folder in all_folders:
                children.setdefault(folder.parent_id, []).append(folder.id)
            target_ids: list[int] = []
            visited: set[int] = set()
            stack = [folder_id]
            while stack:
                current = stack.pop()
                if current in visited:
                    continue
                visited.add(current)
                target_ids.append(current)
                stack.extend(children.get(current, []))
            refs = await FolderItemRepo(session).delete_by_folders(target_ids)
            if refs and await self._sync_on(session):
                unlink_refs = [
                    (uid, chat_id, message_id)
                    for fid, chat_id, message_id in refs
                    if (uid := uid_by_id.get(fid))
                ]
                if unlink_refs:
                    await sync_log.record_unlinks(session, unlink_refs)
                    recorded = True
        if refs:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return [RemovedItemDTO(folder_id=f, chat_id=c, message_id=m) for f, c, m in refs]

    async def snapshot_folder(self, folder_id: int) -> FolderSnapshotDTO | None:
        """Capture a folder subtree (folders + item links) so a delete can be
        undone by restoring it. Returns None if the folder is missing."""
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            all_folders = list(await repo.list_all())
            if not any(f.id == folder_id for f in all_folders):
                return None
            children: dict[int | None, list[int]] = {}
            for folder in all_folders:
                children.setdefault(folder.parent_id, []).append(folder.id)
            subtree_ids: list[int] = []
            visited: set[int] = set()
            stack = [folder_id]
            while stack:
                current = stack.pop()
                if current in visited:
                    continue
                visited.add(current)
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
            by_folder: dict[int, list[FolderItem]] = {}
            for it in await FolderItemRepo(session).list_by_folders(list(subtree)):
                by_folder.setdefault(it.folder_id, []).append(it)
            items = [
                RemovedItemDTO(folder_id=f.id, chat_id=it.chat_id, message_id=it.message_id)
                for f in folders
                for it in by_folder.get(f.id, ())
            ]
            return FolderSnapshotDTO(root_id=folder_id, folders=folders, items=items)

    async def restore_folder(self, snapshot: FolderSnapshotDTO) -> FolderSnapshotDTO | None:
        """Recreate a previously captured subtree. Folder ids change, so the
        freshly-built snapshot (with new ids) is returned for further undo/redo."""
        ordered = _order_snapshot_folders(snapshot)
        if ordered is None:
            return None
        by_id, order = ordered
        recorded = False
        async with self._db.write_session() as session:
            repo = VirtualFolderRepo(session)
            record = await self._sync_on(session)
            folder_hlcs = (
                await sync_log.advance_hlc_batch(session, len(order)) if record and order else None
            )
            id_map: dict[int, int] = {}
            uid_by_id: dict[int, str] = {}
            parent_uid_by_id: dict[int, str | None] = {}
            created_folders: list[VirtualFolder] = []
            for idx, old_id in enumerate(order):
                src = by_id[old_id]
                new_parent, new_parent_uid = await self._resolve_restore_parent(
                    repo, src, old_id, snapshot, id_map, uid_by_id
                )
                created = await self._create_from_snapshot(
                    repo,
                    src,
                    new_parent,
                    last_hlc=folder_hlcs[idx] if folder_hlcs is not None else None,
                )
                id_map[old_id] = created.id
                if created.uid:
                    uid_by_id[created.id] = created.uid
                if new_parent is not None:
                    parent_uid_by_id[new_parent] = new_parent_uid
                created_folders.append(created)
            if record and created_folders:
                await sync_log.record_folder_upserts(
                    session,
                    created_folders,
                    parent_uid_by_id=parent_uid_by_id,
                    hlcs=folder_hlcs,
                )
                recorded = True
            _, items_recorded = await self._link_batch(
                session, snapshot.items, id_map, uid_by_id, record
            )
            recorded = recorded or items_recorded
            new_root = id_map[snapshot.root_id]
        revision.bump()
        if recorded:
            self._notify_sync_op()
        return await self.snapshot_folder(new_root)

    async def _resolve_restore_parent(
        self,
        repo: VirtualFolderRepo,
        src: SnapshotFolderDTO,
        old_id: int,
        snapshot: FolderSnapshotDTO,
        id_map: dict[int, int],
        uid_by_id: dict[int, str],
    ) -> tuple[int | None, str | None]:
        if old_id != snapshot.root_id:
            assert src.parent_id is not None
            parent_id = id_map[src.parent_id]
            return parent_id, uid_by_id.get(parent_id)
        if src.parent_id is not None:
            parent = await repo.get(src.parent_id)
            if parent is not None:
                return parent.id, parent.uid
        return None, None

    async def _create_from_snapshot(
        self,
        repo: VirtualFolderRepo,
        src: SnapshotFolderDTO,
        parent_id: int | None,
        *,
        last_hlc: str | None = None,
    ) -> VirtualFolder:
        return await repo.create(
            name=src.name,
            parent_id=parent_id,
            icon=src.icon,
            sort_order=src.sort_order,
            color=src.color,
            upload_chat_id=src.upload_chat_id,
            last_hlc=last_hlc,
        )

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
            by_folder: dict[int, list[FolderItem]] = {}
            for it in await FolderItemRepo(session).list_all():
                by_folder.setdefault(it.folder_id, []).append(it)
            items = [
                RemovedItemDTO(folder_id=f.id, chat_id=it.chat_id, message_id=it.message_id)
                for f in all_folders
                for it in by_folder.get(f.id, ())
            ]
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
        by_id, order = _order_export_folders(export)
        present = set(by_id)
        recorded = False
        async with self._db.write_session() as session:
            repo = VirtualFolderRepo(session)
            record = await self._sync_on(session)
            folder_hlcs = (
                await sync_log.advance_hlc_batch(session, len(order)) if record and order else None
            )
            id_map: dict[int, int] = {}
            uid_by_id: dict[int, str] = {}
            created_folders: list[VirtualFolder] = []
            for idx, old_id in enumerate(order):
                src = by_id[old_id]
                new_parent = id_map.get(src.parent_id) if src.parent_id in present else None
                created = await self._create_from_snapshot(
                    repo,
                    src,
                    new_parent,
                    last_hlc=folder_hlcs[idx] if folder_hlcs is not None else None,
                )
                id_map[old_id] = created.id
                if created.uid:
                    uid_by_id[created.id] = created.uid
                created_folders.append(created)
            if record and created_folders:
                await sync_log.record_folder_upserts(
                    session,
                    created_folders,
                    parent_uid_by_id=dict(uid_by_id),
                    hlcs=folder_hlcs,
                )
                recorded = True
            linked, items_recorded = await self._link_batch(
                session, export.items, id_map, uid_by_id, record
            )
            recorded = recorded or items_recorded
        if id_map or linked:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return len(id_map), linked

    async def _link_batch(
        self,
        session: AsyncSession,
        items: list[RemovedItemDTO],
        id_map: dict[int, int],
        uid_by_id: dict[int, str],
        record: bool,
    ) -> tuple[int, bool]:
        unique: list[tuple[int, int, int]] = []
        seen: set[tuple[int, int, int]] = set()
        for it in items:
            target = id_map.get(it.folder_id)
            if target is None:
                continue
            key = (target, it.chat_id, it.message_id)
            if key in seen:
                continue
            seen.add(key)
            unique.append(key)
        if not unique:
            return 0, False

        syncable = sum(1 for fid, _, _ in unique if fid in uid_by_id) if record else 0
        hlc_iter = iter(await sync_log.advance_hlc_batch(session, syncable)) if syncable else None
        rows: list[tuple[int, int, int, str | None]] = []
        sync_entries: list[tuple[str, int, int, str]] = []
        for fid, chat_id, message_id in unique:
            uid = uid_by_id.get(fid) if record else None
            if uid and hlc_iter is not None:
                hlc = next(hlc_iter)
                rows.append((fid, chat_id, message_id, hlc))
                sync_entries.append((uid, chat_id, message_id, hlc))
            else:
                rows.append((fid, chat_id, message_id, None))
        await FolderItemRepo(session).link_many(rows)
        if sync_entries:
            await sync_log.record_links_with_hlcs(session, sync_entries)
        return len(unique), bool(sync_entries)

    async def resolve_upload_channel(self, folder_id: int) -> int | None:
        """Effective upload channel: this folder's, else the nearest ancestor's."""
        async with self._db.session() as session:
            repo = VirtualFolderRepo(session)
            cursor: VirtualFolder | None = await repo.get(folder_id)
            visited: set[int] = set()
            while cursor is not None:
                if cursor.id in visited:
                    break
                visited.add(cursor.id)
                if cursor.upload_chat_id is not None:
                    return cursor.upload_chat_id
                cursor = await repo.get(cursor.parent_id) if cursor.parent_id is not None else None
        return None

    async def link_message(
        self, folder_id: int, chat_id: int, message_id: int
    ) -> FolderItemDTO | None:
        recorded = False
        async with self._db.write_session() as session:
            folder = await VirtualFolderRepo(session).get(folder_id)
            if folder is None:
                raise FolderNotFoundError(f"Folder {folder_id} not found")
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
            if await self._sync_on(session) and folder.uid:
                await sync_log.record_link(session, folder.uid, chat_id, message_id, item.id)
                recorded = True
        revision.bump()
        if recorded:
            self._notify_sync_op()
        return dto

    async def unlink_message(self, item_id: int, folder_id: int | None = None) -> bool:
        recorded = False
        async with self._db.write_session() as session:
            item = await session.get(FolderItem, item_id)
            if item is None or (folder_id is not None and item.folder_id != folder_id):
                return False
            record = await self._sync_on(session)
            ref: tuple[str, int, int] | None = None
            if record:
                folder = await VirtualFolderRepo(session).get(item.folder_id)
                if folder and folder.uid:
                    ref = (folder.uid, item.chat_id, item.message_id)
            ok = await FolderItemRepo(session).unlink(item_id)
            if ok and ref is not None:
                await sync_log.record_unlink(session, *ref)
                recorded = True
        if ok:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return ok

    async def unlink_message_by_ref(self, folder_id: int, chat_id: int, message_id: int) -> bool:
        recorded = False
        async with self._db.write_session() as session:
            ok = await FolderItemRepo(session).unlink_by_ref(
                folder_id=folder_id, chat_id=chat_id, message_id=message_id
            )
            if ok and await self._sync_on(session):
                folder = await VirtualFolderRepo(session).get(folder_id)
                if folder and folder.uid:
                    await sync_log.record_unlink(session, folder.uid, chat_id, message_id)
                    recorded = True
        if ok:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return ok

    async def bulk_link_messages(
        self, folder_id: int, refs: Sequence[tuple[int, int]]
    ) -> list[tuple[int, int]]:
        """Atomically link many messages into one folder, skipping duplicates."""
        unique = list(dict.fromkeys((int(c), int(m)) for c, m in refs))
        recorded = False
        async with self._db.write_session() as session:
            folder = await VirtualFolderRepo(session).get(folder_id)
            if folder is None:
                raise FolderNotFoundError(f"Folder {folder_id} not found")
            if not unique:
                return []
            items_repo = FolderItemRepo(session)
            existing = await items_repo.get_existing_refs(folder_id, unique)
            to_add = [ref for ref in unique if ref not in existing]
            if not to_add:
                return []
            record = await self._sync_on(session) and bool(folder.uid)
            hlcs = await sync_log.advance_hlc_batch(session, len(to_add)) if record else None
            rows: list[tuple[int, int, int, str | None]] = []
            sync_entries: list[tuple[str, int, int, str]] = []
            for idx, (chat_id, message_id) in enumerate(to_add):
                hlc = hlcs[idx] if hlcs is not None else None
                rows.append((folder_id, chat_id, message_id, hlc))
                if hlc is not None and folder.uid:
                    sync_entries.append((folder.uid, chat_id, message_id, hlc))
            await items_repo.link_many(rows)
            if sync_entries:
                await sync_log.record_links_with_hlcs(session, sync_entries)
                recorded = True
        revision.bump()
        if recorded:
            self._notify_sync_op()
        return to_add

    async def bulk_unlink_messages(
        self, folder_id: int, refs: Sequence[tuple[int, int]]
    ) -> list[tuple[int, int]]:
        """Atomically unlink many messages from one folder in a single transaction."""
        unique = list(dict.fromkeys((int(c), int(m)) for c, m in refs))
        recorded = False
        async with self._db.write_session() as session:
            folder = await VirtualFolderRepo(session).get(folder_id)
            if folder is None:
                raise FolderNotFoundError(f"Folder {folder_id} not found")
            if not unique:
                return []
            removed = await FolderItemRepo(session).unlink_many_by_refs(folder_id, unique)
            if removed and await self._sync_on(session) and folder.uid:
                await sync_log.record_unlinks(
                    session, [(folder.uid, cid, mid) for cid, mid in removed]
                )
                recorded = True
        if removed:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return removed

    async def bulk_move_messages(
        self,
        source_folder_id: int,
        target_folder_id: int,
        refs: Sequence[tuple[int, int]],
    ) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
        """Atomically move messages from source to target in one transaction.

        Returns ``(linked_in_target, unlinked_from_source)`` so undo replays
        exact deltas even when some items were already present in target.
        """
        unique = list(dict.fromkeys((int(c), int(m)) for c, m in refs))
        recorded = False
        async with self._db.write_session() as session:
            repo = VirtualFolderRepo(session)
            src = await repo.get(source_folder_id)
            if src is None:
                raise FolderNotFoundError(f"Folder {source_folder_id} not found")
            dst = await repo.get(target_folder_id)
            if dst is None:
                raise FolderNotFoundError(f"Folder {target_folder_id} not found")
            if source_folder_id == target_folder_id or not unique:
                return [], []
            items_repo = FolderItemRepo(session)
            existing_dst = await items_repo.get_existing_refs(target_folder_id, unique)
            unlinked = await items_repo.unlink_many_by_refs(source_folder_id, unique)
            if not unlinked:
                return [], []
            to_link = [ref for ref in unlinked if ref not in existing_dst]
            record = await self._sync_on(session)
            if to_link:
                hlcs = (
                    await sync_log.advance_hlc_batch(session, len(to_link))
                    if record and dst.uid
                    else None
                )
                rows: list[tuple[int, int, int, str | None]] = []
                sync_entries: list[tuple[str, int, int, str]] = []
                for idx, (chat_id, message_id) in enumerate(to_link):
                    hlc = hlcs[idx] if hlcs is not None else None
                    rows.append((target_folder_id, chat_id, message_id, hlc))
                    if hlc is not None and dst.uid:
                        sync_entries.append((dst.uid, chat_id, message_id, hlc))
                await items_repo.link_many(rows)
                if sync_entries:
                    await sync_log.record_links_with_hlcs(session, sync_entries)
                    recorded = True
            if record and src.uid:
                await sync_log.record_unlinks(
                    session, [(src.uid, cid, mid) for cid, mid in unlinked]
                )
                recorded = True
        revision.bump()
        if recorded:
            self._notify_sync_op()
        return to_link, unlinked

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

    async def list_all_items(self) -> list[FolderItemDTO]:
        async with self._db.session() as session:
            items = await FolderItemRepo(session).list_all()
            return [
                FolderItemDTO(
                    id=i.id,
                    folder_id=i.folder_id,
                    chat_id=i.chat_id,
                    message_id=i.message_id,
                )
                for i in items
            ]
