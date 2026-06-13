"""Tests for the mount path/name resolution over bookmark folders."""

from __future__ import annotations

import sys
from dataclasses import dataclass

import pytest

from corbula.db.session import Database
from corbula.mount.tree import (
    POSIX_NAMES,
    WINDOWS_NAMES,
    DirEntry,
    FileEntry,
    MountTree,
    is_reserved_path,
)
from corbula.services.folder_service import FolderService

pytestmark = pytest.mark.asyncio

_DATE = "2024-01-02T03:04:05+00:00"


@dataclass
class _Msg:
    file_name: str | None
    mime_type: str | None
    size: int | None
    date_iso: str = _DATE


class _FakeReader:
    def __init__(self, messages: dict[tuple[int, int], _Msg | None]) -> None:
        self._messages = messages

    async def resolve_message(self, chat_id: int, message_id: int) -> _Msg | None:
        return self._messages.get((chat_id, message_id))


async def test_root_lists_top_level_folders_only(db: Database) -> None:
    folders = FolderService(db=db)
    a = await folders.create_folder(name="Alpha")
    await folders.create_folder(name="Beta")
    await folders.create_folder(name="Child", parent_id=a.id)

    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)
    listing = await tree.list_folder(None)

    assert {d.name for d in listing.dirs} == {"Alpha", "Beta"}
    assert listing.files == []


async def test_nested_folder_lists_subfolders_and_files(db: Database) -> None:
    folders = FolderService(db=db)
    parent = await folders.create_folder(name="Media")
    await folders.create_folder(name="Sub", parent_id=parent.id)
    await folders.link_message(parent.id, chat_id=10, message_id=1)

    reader = _FakeReader({(10, 1): _Msg(file_name="clip.mp4", mime_type="video/mp4", size=2048)})
    tree = MountTree(folders, reader, names=WINDOWS_NAMES)
    listing = await tree.list_folder(parent.id)

    assert [d.name for d in listing.dirs] == ["Sub"]
    assert len(listing.files) == 1
    assert listing.files[0].name == "clip.mp4"
    assert listing.files[0].size == 2048
    assert listing.files[0].mtime > 0


async def test_duplicate_file_names_are_deduplicated(db: Database) -> None:
    folders = FolderService(db=db)
    folder = await folders.create_folder(name="Dupes")
    await folders.link_message(folder.id, chat_id=10, message_id=1)
    await folders.link_message(folder.id, chat_id=10, message_id=2)

    reader = _FakeReader(
        {
            (10, 1): _Msg(file_name="clip.mp4", mime_type="video/mp4", size=1),
            (10, 2): _Msg(file_name="clip.mp4", mime_type="video/mp4", size=2),
        }
    )
    tree = MountTree(folders, reader, names=WINDOWS_NAMES)
    listing = await tree.list_folder(folder.id)

    assert {f.name for f in listing.files} == {"clip.mp4", "clip (2).mp4"}


async def test_file_without_name_synthesises_one(db: Database) -> None:
    folders = FolderService(db=db)
    folder = await folders.create_folder(name="Anon")
    await folders.link_message(folder.id, chat_id=10, message_id=42)

    reader = _FakeReader({(10, 42): _Msg(file_name=None, mime_type="image/jpeg", size=5)})
    tree = MountTree(folders, reader, names=WINDOWS_NAMES)
    listing = await tree.list_folder(folder.id)

    assert listing.files[0].name == "42.jpg"


async def test_forbidden_characters_are_sanitised(db: Database) -> None:
    folders = FolderService(db=db)
    await folders.create_folder(name="a/b:c?")

    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)
    listing = await tree.list_folder(None)

    assert listing.dirs[0].name == "a_b_c_"


async def test_resolve_root_and_paths(db: Database) -> None:
    folders = FolderService(db=db)
    parent = await folders.create_folder(name="Top")
    child = await folders.create_folder(name="Inner", parent_id=parent.id)
    await folders.link_message(parent.id, chat_id=10, message_id=1)
    reader = _FakeReader({(10, 1): _Msg(file_name="song.mp3", mime_type="audio/mpeg", size=9)})
    tree = MountTree(folders, reader, names=WINDOWS_NAMES)

    root = await tree.resolve("\\")
    assert isinstance(root, DirEntry)
    assert root.folder_id is None

    inner = await tree.resolve("\\Top\\Inner")
    assert isinstance(inner, DirEntry)
    assert inner.folder_id == child.id

    song = await tree.resolve("\\Top\\song.mp3")
    assert isinstance(song, FileEntry)
    assert song.message_id == 1

    assert await tree.resolve("\\Top\\missing.txt") is None
    assert await tree.resolve("\\Nope") is None


async def test_missing_message_is_skipped(db: Database) -> None:
    folders = FolderService(db=db)
    folder = await folders.create_folder(name="Ghosts")
    await folders.link_message(folder.id, chat_id=10, message_id=1)
    await folders.link_message(folder.id, chat_id=10, message_id=2)

    reader = _FakeReader(
        {
            (10, 1): _Msg(file_name="here.bin", mime_type=None, size=1),
            (10, 2): None,  # deleted on Telegram
        }
    )
    tree = MountTree(folders, reader, names=WINDOWS_NAMES)
    listing = await tree.list_folder(folder.id)

    assert [f.name for f in listing.files] == ["here.bin"]


# -- writes (append-only) -----------------------------------------------------


async def test_resolve_parent_splits_path(db: Database) -> None:
    folders = FolderService(db=db)
    top = await folders.create_folder(name="Top")
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)

    parent, name = await tree.resolve_parent("\\Top\\new.bin")
    assert isinstance(parent, DirEntry)
    assert parent.folder_id == top.id
    assert name == "new.bin"

    root_parent, root_name = await tree.resolve_parent("\\Top")
    assert isinstance(root_parent, DirEntry)
    assert root_parent.folder_id is None
    assert root_name == "Top"


async def test_create_directory_at_root_and_nested(db: Database) -> None:
    folders = FolderService(db=db)
    top = await folders.create_folder(name="Top")
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)

    root_dir = await tree.create_directory("\\Fresh")
    assert isinstance(root_dir, DirEntry)
    all_folders = {f.name: f for f in await folders.list_folders()}
    assert all_folders["Fresh"].parent_id is None

    nested = await tree.create_directory("\\Top\\Inner")
    assert isinstance(nested, DirEntry)
    assert {f.parent_id for f in await folders.list_folders() if f.name == "Inner"} == {top.id}


async def test_is_reserved_path_flags_shell_junk() -> None:
    assert WINDOWS_NAMES.is_reserved("\\$Recycle.Bin")
    assert WINDOWS_NAMES.is_reserved("\\$RECYCLE.BIN\\S-1-5-21\\file")
    assert WINDOWS_NAMES.is_reserved("\\Movies\\$Recycle.Bin")
    assert WINDOWS_NAMES.is_reserved("\\System Volume Information")
    assert WINDOWS_NAMES.is_reserved("\\Movies\\desktop.ini")
    assert not WINDOWS_NAMES.is_reserved("\\Movies\\clip.mp4")
    assert not WINDOWS_NAMES.is_reserved("\\Holiday Photos")


async def test_module_is_reserved_path_uses_active_platform_policy() -> None:
    junk = "\\$Recycle.Bin" if sys.platform == "win32" else "/.Trash"
    assert is_reserved_path(junk)


async def test_posix_tree_resolves_slash_paths(db: Database) -> None:
    folders = FolderService(db=db)
    parent = await folders.create_folder(name="Top")
    await folders.link_message(parent.id, chat_id=10, message_id=1)
    reader = _FakeReader({(10, 1): _Msg(file_name="song.mp3", mime_type="audio/mpeg", size=9)})
    tree = MountTree(folders, reader, names=POSIX_NAMES)

    song = await tree.resolve("/Top/song.mp3")
    assert isinstance(song, FileEntry)
    assert song.message_id == 1

    parent_entry, name = await tree.resolve_parent("/Top/new.bin")
    assert isinstance(parent_entry, DirEntry)
    assert name == "new.bin"

    assert await tree.create_directory("/.Trash-1000") is None
    assert await tree.upload_target("/Top/.DS_Store") is None


async def test_create_directory_rejects_recycle_bin(db: Database) -> None:
    folders = FolderService(db=db)
    await folders.create_folder(name="Movies")
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)

    assert await tree.create_directory("\\$Recycle.Bin") is None
    assert await tree.create_directory("\\Movies\\$Recycle.Bin") is None
    # No junk folder leaked into the tree.
    assert all(not f.name.startswith("$") for f in await folders.list_folders())


async def test_upload_target_rejects_reserved(db: Database) -> None:
    folders = FolderService(db=db)
    await folders.create_folder(name="Movies")
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)

    assert await tree.upload_target("\\Movies\\$Recycle.Bin\\file.bin") is None
    assert await tree.upload_target("\\Movies\\desktop.ini") is None


async def test_create_directory_reuses_existing_name(db: Database) -> None:
    folders = FolderService(db=db)
    first = await folders.create_folder(name="test3")
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)

    again = await tree.create_directory("\\test3")  # copy-merge re-creates the dir
    assert isinstance(again, DirEntry)
    assert again.folder_id == first.id
    assert [f.name for f in await folders.list_folders()].count("test3") == 1  # no dupe row


async def test_create_directory_under_missing_parent_returns_none(db: Database) -> None:
    folders = FolderService(db=db)
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)
    assert await tree.create_directory("\\Nope\\Inner") is None


async def test_upload_target_requires_bound_channel(db: Database) -> None:
    folders = FolderService(db=db)
    top = await folders.create_folder(name="Top")
    child = await folders.create_folder(name="Child", parent_id=top.id)
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)

    # No bound channel yet (directly or via an ancestor): nowhere to upload.
    assert await tree.upload_target("\\Top\\song.mp3") is None
    assert await tree.upload_target("\\loose.txt") is None  # root

    await folders.set_upload_channel(top.id, 555)
    assert await tree.upload_target("\\Top\\song.mp3") == (top.id, "song.mp3")
    assert await tree.upload_target("\\Top\\Child\\clip.mp4") == (child.id, "clip.mp4")  # inherited


async def test_unlink_path_removes_link(db: Database) -> None:
    folders = FolderService(db=db)
    folder = await folders.create_folder(name="Box")
    await folders.link_message(folder.id, chat_id=10, message_id=1)
    reader = _FakeReader({(10, 1): _Msg(file_name="gone.bin", mime_type=None, size=1)})
    tree = MountTree(folders, reader, names=WINDOWS_NAMES)

    assert await tree.unlink_path("\\Box\\gone.bin") is True
    assert await folders.list_items(folder.id) == []
    assert await tree.unlink_path("\\Box\\gone.bin") is False


async def test_delete_directory(db: Database) -> None:
    folders = FolderService(db=db)
    await folders.create_folder(name="Trash")
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)

    assert await tree.delete_directory("\\Trash") is True
    assert await folders.list_folders() == []
    assert await tree.delete_directory("\\Trash") is False


async def test_rename_directory_relabels_and_reparents(db: Database) -> None:
    folders = FolderService(db=db)
    a = await folders.create_folder(name="A")
    b = await folders.create_folder(name="B")
    moved = await folders.create_folder(name="Move", parent_id=a.id)
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)

    # Rename in place.
    assert await tree.rename_directory("\\A\\Move", "\\A\\Renamed") is True
    by_id = {f.id: f for f in await folders.list_folders()}
    assert by_id[moved.id].name == "Renamed"
    assert by_id[moved.id].parent_id == a.id

    # Reparent A -> B.
    assert await tree.rename_directory("\\A\\Renamed", "\\B\\Renamed") is True
    by_id = {f.id: f for f in await folders.list_folders()}
    assert by_id[moved.id].parent_id == b.id


async def test_rename_directory_rejects_missing(db: Database) -> None:
    folders = FolderService(db=db)
    tree = MountTree(folders, _FakeReader({}), names=WINDOWS_NAMES)
    assert await tree.rename_directory("\\Ghost", "\\Other") is False
