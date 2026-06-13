"""Unit tests for SQLAlchemy repositories."""

from __future__ import annotations

import pytest

from corbula.db.repositories import (
    FolderItemRepo,
    PinnedOverrideRepo,
    SettingRepo,
    VirtualFolderRepo,
)
from corbula.db.session import Database

pytestmark = pytest.mark.asyncio


async def test_virtual_folder_crud(db: Database) -> None:
    async with db.session() as session:
        repo = VirtualFolderRepo(session)
        root = await repo.create(name="Videos")
        child = await repo.create(name="2026", parent_id=root.id)
        assert child.parent_id == root.id

    async with db.session() as session:
        repo = VirtualFolderRepo(session)
        assert len(await repo.list_all()) == 2
        assert await repo.rename(root.id, "Media")
        assert not await repo.rename(9999, "X")


async def test_folder_items_unique(db: Database) -> None:
    async with db.session() as session:
        folder = await VirtualFolderRepo(session).create(name="F")
        items = FolderItemRepo(session)
        first = await items.link(folder_id=folder.id, chat_id=1, message_id=42)
        assert first.id is not None

    with pytest.raises(Exception):  # noqa: B017
        async with db.session() as session:
            await FolderItemRepo(session).link(folder_id=folder.id, chat_id=1, message_id=42)


async def test_folder_item_unlink_variants(db: Database) -> None:
    async with db.session() as session:
        folder = await VirtualFolderRepo(session).create(name="Refs")
        items = FolderItemRepo(session)
        a = await items.link(folder_id=folder.id, chat_id=2, message_id=100)
        await items.link(folder_id=folder.id, chat_id=2, message_id=101)

    async with db.session() as session:
        items = FolderItemRepo(session)
        assert await items.unlink(a.id) is True
        assert await items.unlink(a.id) is False
        assert await items.unlink_by_ref(folder.id, 2, 101) is True
        assert await items.unlink_by_ref(folder.id, 2, 101) is False
        assert len(await items.list_by_folder(folder.id)) == 0


async def test_pinned_override_upsert(db: Database) -> None:
    async with db.session() as session:
        repo = PinnedOverrideRepo(session)
        row = await repo.upsert(chat_id=1, message_id=10, hidden=True)
        assert row.hidden is True
        row2 = await repo.upsert(chat_id=1, message_id=10, custom_label="Keep")
        assert row2.id == row.id
        assert row2.hidden is True
        assert row2.custom_label == "Keep"


async def test_settings_repo(db: Database) -> None:
    async with db.session() as session:
        repo = SettingRepo(session)
        assert await repo.get("theme") is None
        await repo.set("theme", "dark")
    async with db.session() as session:
        assert await SettingRepo(session).get("theme") == "dark"
