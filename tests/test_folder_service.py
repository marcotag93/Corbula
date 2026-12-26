"""Service-layer tests for virtual folders."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from corbula.db.session import Database
from corbula.services import revision
from corbula.services.folder_service import (
    FolderNotFoundError,
    FolderService,
    FolderSnapshotDTO,
    InvalidFolderStructureError,
    LibraryExportDTO,
    RemovedItemDTO,
    SnapshotFolderDTO,
)

pytestmark = pytest.mark.asyncio


async def test_revision_bumps_on_mutations_only(db: Database) -> None:
    service = FolderService(db=db)
    start = revision.current()

    folder = await service.create_folder(name="Vids")
    assert revision.current() == start + 1

    # A read does not bump.
    before = revision.current()
    await service.list_folders()
    assert revision.current() == before

    assert await service.link_message(folder.id, chat_id=1, message_id=2) is not None
    assert revision.current() == before + 1

    # A no-op mutation (missing folder) does not bump.
    before = revision.current()
    assert not await service.rename_folder(9999, "X")
    assert revision.current() == before

    # A real rename and delete each bump once.
    assert await service.rename_folder(folder.id, "Movies")
    assert await service.delete_folder(folder.id)
    assert revision.current() == before + 2


async def test_create_and_link_never_touches_telegram(db: Database) -> None:
    service = FolderService(db=db)
    folder = await service.create_folder(name="Videos")
    linked = await service.link_message(folder.id, chat_id=100, message_id=7)
    assert linked is not None
    assert linked.folder_id == folder.id

    # Second link with same (folder, chat, msg) must be rejected (unique)
    dup = await service.link_message(folder.id, chat_id=100, message_id=7)
    assert dup is None

    items = await service.list_items(folder.id)
    assert len(items) == 1
    assert items[0].chat_id == 100

    assert await service.unlink_message(items[0].id)
    assert await service.list_items(folder.id) == []


async def test_rename_and_delete(db: Database) -> None:
    service = FolderService(db=db)
    f = await service.create_folder(name="A")
    assert await service.rename_folder(f.id, "B")
    assert not await service.rename_folder(999, "X")
    assert await service.delete_folder(f.id)
    assert not await service.delete_folder(f.id)


async def test_move_folder_into_subfolder(db: Database) -> None:
    service = FolderService(db=db)
    parent = await service.create_folder(name="Parent")
    child = await service.create_folder(name="Child")

    assert await service.move_folder(child.id, parent.id)
    folders = {f.id: f for f in await service.list_folders()}
    assert folders[child.id].parent_id == parent.id

    # Move back to root.
    assert await service.move_folder(child.id, None)
    folders = {f.id: f for f in await service.list_folders()}
    assert folders[child.id].parent_id is None


async def test_move_folder_rejects_cycles_and_missing(db: Database) -> None:
    service = FolderService(db=db)
    a = await service.create_folder(name="A")
    b = await service.create_folder(name="B")
    await service.move_folder(b.id, a.id)

    # A under its own descendant B -> cycle.
    assert not await service.move_folder(a.id, b.id)
    # A under itself.
    assert not await service.move_folder(a.id, a.id)
    # Missing target / missing folder.
    assert not await service.move_folder(a.id, 999)
    assert not await service.move_folder(999, a.id)


async def test_reorder_folders_sets_sequence(db: Database) -> None:
    service = FolderService(db=db)
    a = await service.create_folder(name="A")
    b = await service.create_folder(name="B")
    c = await service.create_folder(name="C")

    assert await service.reorder_folders(None, [c.id, a.id, b.id])
    order = [f.id for f in await service.list_folders() if f.parent_id is None]
    assert order == [c.id, a.id, b.id]


async def test_reorder_folders_reparents_into_sibling_group(db: Database) -> None:
    service = FolderService(db=db)
    parent = await service.create_folder(name="Parent")
    x = await service.create_folder(name="X", parent_id=parent.id)
    loose = await service.create_folder(name="Loose")

    # Drop the root "Loose" before "X" inside Parent.
    assert await service.reorder_folders(parent.id, [loose.id, x.id])
    folders = {f.id: f for f in await service.list_folders()}
    assert folders[loose.id].parent_id == parent.id
    children = [f.id for f in await service.list_folders() if f.parent_id == parent.id]
    assert children == [loose.id, x.id]


async def test_reorder_folders_rejects_cycle_and_missing(db: Database) -> None:
    service = FolderService(db=db)
    a = await service.create_folder(name="A")
    b = await service.create_folder(name="B")
    await service.move_folder(b.id, a.id)

    # Nest A under its own descendant B -> cycle.
    assert not await service.reorder_folders(b.id, [a.id])
    # Missing folder in the list.
    assert not await service.reorder_folders(None, [a.id, 999])
    # Missing target parent.
    assert not await service.reorder_folders(999, [a.id])
    # Empty / duplicate ids.
    assert not await service.reorder_folders(None, [])
    assert not await service.reorder_folders(None, [a.id, a.id])


async def test_set_color(db: Database) -> None:
    service = FolderService(db=db)
    f = await service.create_folder(name="Tinted")
    assert await service.set_color(f.id, "#41d3da")
    folders = {x.id: x for x in await service.list_folders()}
    assert folders[f.id].color == "#41d3da"
    assert await service.set_color(f.id, None)
    folders = {x.id: x for x in await service.list_folders()}
    assert folders[f.id].color is None
    assert not await service.set_color(999, "#ffffff")


async def test_clear_folder_contents_recurses_but_keeps_folders(db: Database) -> None:
    service = FolderService(db=db)
    root = await service.create_folder(name="Root")
    child = await service.create_folder(name="Child", parent_id=root.id)
    await service.link_message(root.id, chat_id=10, message_id=1)
    await service.link_message(child.id, chat_id=10, message_id=2)

    removed = await service.clear_folder_contents(root.id)
    assert removed is not None
    assert {(r.folder_id, r.chat_id, r.message_id) for r in removed} == {
        (root.id, 10, 1),
        (child.id, 10, 2),
    }
    assert await service.list_items(root.id) == []
    assert await service.list_items(child.id) == []
    # The folders themselves survive.
    ids = {f.id for f in await service.list_folders()}
    assert {root.id, child.id} <= ids

    assert await service.clear_folder_contents(999) is None


async def test_snapshot_and_restore_roundtrip(db: Database) -> None:
    service = FolderService(db=db)
    root = await service.create_folder(name="Root")
    child = await service.create_folder(name="Child", parent_id=root.id)
    await service.set_color(child.id, "#abcdef")
    await service.set_upload_channel(root.id, chat_id=555)
    await service.link_message(root.id, chat_id=10, message_id=1)
    await service.link_message(child.id, chat_id=10, message_id=2)

    snapshot = await service.snapshot_folder(root.id)
    assert snapshot is not None
    assert snapshot.root_id == root.id
    assert {f.name for f in snapshot.folders} == {"Root", "Child"}
    assert len(snapshot.items) == 2

    assert await service.delete_folder(root.id)
    assert {f.name for f in await service.list_folders()} == set()

    restored = await service.restore_folder(snapshot)
    assert restored is not None
    folders = {f.name: f for f in await service.list_folders()}
    assert set(folders) == {"Root", "Child"}
    # Attributes survive the round-trip.
    assert folders["Root"].upload_chat_id == 555
    assert folders["Child"].color == "#abcdef"
    assert folders["Child"].parent_id == folders["Root"].id
    # Item links are re-created with the new folder ids.
    assert {i.message_id for i in await service.list_items(folders["Root"].id)} == {1}
    assert {i.message_id for i in await service.list_items(folders["Child"].id)} == {2}

    assert await service.snapshot_folder(999) is None


async def test_export_and_import_library_roundtrip(db: Database) -> None:
    service = FolderService(db=db)
    root = await service.create_folder(name="Root")
    child = await service.create_folder(name="Child", parent_id=root.id)
    await service.set_color(child.id, "#abcdef")
    await service.set_upload_channel(root.id, chat_id=555)
    await service.link_message(root.id, chat_id=10, message_id=1)
    await service.link_message(child.id, chat_id=10, message_id=2)

    export = await service.export_library()
    assert {f.name for f in export.folders} == {"Root", "Child"}
    assert len(export.items) == 2

    # Re-import into the same DB — creates fresh rows, never reuses ids.
    folders, items = await service.import_library(export)
    assert folders == 2
    assert items == 2

    names = [f.name for f in await service.list_folders()]
    assert names.count("Root") == 2
    assert names.count("Child") == 2


async def test_export_subtree_only_captures_descendants(db: Database) -> None:
    service = FolderService(db=db)
    root = await service.create_folder(name="Root")
    child = await service.create_folder(name="Child", parent_id=root.id)
    other = await service.create_folder(name="Other")
    await service.link_message(child.id, chat_id=10, message_id=3)
    await service.link_message(other.id, chat_id=10, message_id=4)

    export = await service.export_subtree(root.id)
    assert export is not None
    assert {f.name for f in export.folders} == {"Root", "Child"}
    assert {i.message_id for i in export.items} == {3}

    assert await service.export_subtree(999) is None


async def test_import_subtree_lands_at_root_when_parent_absent(db: Database) -> None:
    service = FolderService(db=db)
    root = await service.create_folder(name="Root")
    child = await service.create_folder(name="Child", parent_id=root.id)
    await service.link_message(child.id, chat_id=10, message_id=5)
    export = await service.export_subtree(root.id)
    assert export is not None

    # Fresh service against a folder set where the original ids no longer apply.
    await service.delete_folder(root.id)
    assert await service.list_folders() == []

    folders, items = await service.import_library(export)
    assert folders == 2
    assert items == 1
    by_name = {f.name: f for f in await service.list_folders()}
    assert by_name["Root"].parent_id is None
    assert by_name["Child"].parent_id == by_name["Root"].id


async def test_resolve_upload_channel_inherits_from_ancestor(db: Database) -> None:
    service = FolderService(db=db)
    root = await service.create_folder(name="Root")
    mid = await service.create_folder(name="Mid", parent_id=root.id)
    leaf = await service.create_folder(name="Leaf", parent_id=mid.id)

    assert await service.resolve_upload_channel(leaf.id) is None

    assert await service.set_upload_channel(root.id, 555)
    assert await service.resolve_upload_channel(leaf.id) == 555

    # Nearer ancestor overrides.
    assert await service.set_upload_channel(mid.id, 777)
    assert await service.resolve_upload_channel(leaf.id) == 777

    # Clearing falls back up the chain again.
    assert await service.set_upload_channel(mid.id, None)
    assert await service.resolve_upload_channel(leaf.id) == 555


async def test_delete_folder_if_empty_guards_against_non_empty(db: Database) -> None:
    service = FolderService(db=db)
    parent = await service.create_folder(name="Parent")
    child = await service.create_folder(name="Child", parent_id=parent.id)
    with_item = await service.create_folder(name="WithItem")
    item = await service.link_message(with_item.id, chat_id=10, message_id=1)
    assert item is not None

    assert await service.delete_folder_if_empty(parent.id) is False
    assert await service.delete_folder_if_empty(with_item.id) is False
    assert await service.delete_folder_if_empty(9999) is False

    assert await service.delete_folder_if_empty(child.id) is True
    assert await service.delete_folder_if_empty(parent.id) is True
    assert await service.unlink_message(item.id) is True
    assert await service.delete_folder_if_empty(with_item.id) is True


async def test_traversals_terminate_on_corrupted_cycle(db: Database) -> None:
    service = FolderService(db=db)
    a = await service.create_folder(name="A")
    b = await service.create_folder(name="B", parent_id=a.id)
    await service.link_message(a.id, chat_id=10, message_id=1)
    # Inject a corrupted parent cycle directly in SQLite.
    async with db.write_session() as session:
        await session.execute(
            text("UPDATE virtual_folders SET parent_id = :b WHERE id = :a"),
            {"a": a.id, "b": b.id},
        )

    assert await service.resolve_upload_channel(a.id) is None
    assert await service.move_folder(a.id, b.id) is False
    assert await service.reorder_folders(b.id, [a.id]) is False
    snap = await service.snapshot_folder(a.id)
    assert snap is not None and {f.id for f in snap.folders} == {a.id, b.id}
    removed = await service.clear_folder_contents(a.id)
    assert removed is not None and len(removed) == 1


async def test_create_link_unlink_missing_folder_and_scope(db: Database) -> None:
    service = FolderService(db=db)
    with pytest.raises(FolderNotFoundError):
        await service.create_folder(name="Orphan", parent_id=9999)
    with pytest.raises(FolderNotFoundError):
        await service.link_message(9999, chat_id=1, message_id=2)

    a = await service.create_folder(name="A")
    b = await service.create_folder(name="B")
    item = await service.link_message(a.id, chat_id=1, message_id=2)
    assert item is not None
    assert await service.unlink_message(item.id, folder_id=b.id) is False
    assert len(await service.list_items(a.id)) == 1
    assert await service.unlink_message(item.id, folder_id=a.id) is True


async def test_restore_and_import_reject_cycles_duplicates_and_fallback_parent(
    db: Database,
) -> None:
    service = FolderService(db=db)
    dup_snap = FolderSnapshotDTO(
        root_id=1,
        folders=[
            SnapshotFolderDTO(1, None, "A", None, 0, None, None),
            SnapshotFolderDTO(1, None, "Dup", None, 0, None, None),
        ],
        items=[],
    )
    with pytest.raises(InvalidFolderStructureError):
        await service.restore_folder(dup_snap)

    cyclic_import = LibraryExportDTO(
        folders=[
            SnapshotFolderDTO(1, 2, "A", None, 0, None, None),
            SnapshotFolderDTO(2, 1, "B", None, 0, None, None),
        ],
        items=[],
    )
    with pytest.raises(InvalidFolderStructureError):
        await service.import_library(cyclic_import)

    # Restore with orphan item reference -> rejected.
    orphan_snap = FolderSnapshotDTO(
        root_id=10,
        folders=[SnapshotFolderDTO(10, None, "Root", None, 0, None, None)],
        items=[RemovedItemDTO(999, 1, 5)],
    )
    with pytest.raises(InvalidFolderStructureError):
        await service.restore_folder(orphan_snap)

    # Restore with deleted external parent falls back cleanly to root + deduplicates items.
    snap = FolderSnapshotDTO(
        root_id=10,
        folders=[SnapshotFolderDTO(10, 9999, "Rescued", None, 0, None, None)],
        items=[RemovedItemDTO(10, 1, 5), RemovedItemDTO(10, 1, 5)],
    )
    restored = await service.restore_folder(snap)
    assert restored is not None
    assert restored.folders[0].parent_id is None
    assert len(restored.items) == 1


async def test_export_snapshot_and_chunked_delete_avoid_n_plus_one(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import event

    from corbula.db import repositories

    service = FolderService(db=db)
    root = await service.create_folder(name="Root")
    for i in range(15):
        child = await service.create_folder(name=f"Sub-{i}", parent_id=root.id)
        await service.link_message(child.id, chat_id=10, message_id=100 + i)

    statements: list[str] = []

    def _on_before_cursor(
        _conn: object,
        _cursor: object,
        statement: str,
        _params: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", _on_before_cursor)
    try:
        statements.clear()
        exported = await service.export_library()
        export_selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        assert len(exported.folders) == 16
        assert len(exported.items) == 15
        assert len(export_selects) == 2

        statements.clear()
        snap = await service.snapshot_folder(root.id)
        snap_selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        assert snap is not None
        assert len(snap.items) == 15
        assert len(snap_selects) == 2
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", _on_before_cursor)

    # Chunked IN (...) handles folder counts larger than _IN_CHUNK_SIZE.
    monkeypatch.setattr(repositories, "_IN_CHUNK_SIZE", 4)
    removed = await service.clear_folder_contents(root.id)
    assert removed is not None
    assert len(removed) == 15
    assert await service.list_all_items() == []
