"""create_all must add new additive columns to legacy tables without data loss."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.db.session import Database

pytestmark = pytest.mark.asyncio


class _MemDatabase(Database):
    def __init__(self, url: str) -> None:
        self._engine = create_async_engine(
            url, future=True, poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
        self._sessionmaker = async_sessionmaker(self._engine, expire_on_commit=False)
        self._settings = None  # type: ignore[assignment]


async def test_create_all_backfills_missing_column() -> None:
    db = _MemDatabase("sqlite+aiosqlite:///:memory:")
    # Simulate a pre-"color" install: a virtual_folders table without the column.
    async with db.engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE virtual_folders ("
                "id INTEGER PRIMARY KEY, parent_id INTEGER, name VARCHAR(255), "
                "sort_order INTEGER, icon VARCHAR(64), upload_chat_id BIGINT, "
                "created_at DATETIME)"
            )
        )
        await conn.execute(text("INSERT INTO virtual_folders (id, name) VALUES (1, 'Legacy')"))

    await db.create_all()

    async with db.engine.begin() as conn:
        cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(virtual_folders)")))}
        assert "color" in cols
        row = (await conn.execute(text("SELECT name, color FROM virtual_folders WHERE id=1"))).one()
        assert row[0] == "Legacy"  # the existing row survived
        assert row[1] is None

    # Idempotent: a second run must not fail.
    await db.create_all()
    await db.dispose()


async def test_file_db_uses_wal_and_pragmas(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # WAL is a no-op on :memory:, so exercise a real file DB.
    db_file = tmp_path / "corbula.sqlite3"
    db = _MemDatabase(f"sqlite+aiosqlite:///{db_file}")
    await db.create_all()

    async with db.engine.connect() as conn:
        journal = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
        fk = (await conn.execute(text("PRAGMA foreign_keys"))).scalar()
        sync = (await conn.execute(text("PRAGMA synchronous"))).scalar()
    assert journal == "wal"
    assert fk == 1
    assert sync == 1  # NORMAL

    await db.dispose()


async def test_create_all_backfills_missing_indexes() -> None:
    db = _MemDatabase("sqlite+aiosqlite:///:memory:")
    # A pre-index install: folder_items without the hot-path indexes.
    async with db.engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE folder_items ("
                "id INTEGER PRIMARY KEY, folder_id INTEGER, chat_id BIGINT, "
                "message_id BIGINT, added_at DATETIME)"
            )
        )

    await db.create_all()

    async with db.engine.begin() as conn:
        names = {row[1] for row in (await conn.execute(text("PRAGMA index_list(folder_items)")))}
    assert "ix_folder_items_folder_id" in names
    assert "ix_folder_items_chat_message" in names

    await db.create_all()  # idempotent
    await db.dispose()
