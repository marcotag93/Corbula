"""create_all must add new additive columns to legacy tables without data loss."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.db import session as db_session
from corbula.db.session import Database
from corbula.services.folder_service import FolderService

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
        timeout = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
        journal = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
        fk = (await conn.execute(text("PRAGMA foreign_keys"))).scalar()
        sync = (await conn.execute(text("PRAGMA synchronous"))).scalar()
    assert timeout == 5000
    assert journal == "wal"
    assert fk == 1
    assert sync == 1  # NORMAL

    await db.dispose()


async def test_concurrent_write_sessions_avoid_sqlite_busy(tmp_path) -> None:  # type: ignore[no-untyped-def]
    db_file = tmp_path / "concurrent.sqlite3"
    db = Database(
        settings=type("S", (), {"database_url": f"sqlite+aiosqlite:///{db_file}"})()  # type: ignore[arg-type]
    )
    await db.create_all()
    service = FolderService(db=db)

    async def _worker(idx: int) -> None:
        folder = await service.create_folder(name=f"F-{idx}")
        await service.link_message(folder.id, chat_id=10, message_id=idx)

    await asyncio.gather(*(_worker(i) for i in range(15)))
    assert len(await service.list_folders()) == 15
    await db.dispose()


async def test_add_missing_columns_requires_server_default_for_not_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _MemDatabase("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.execute(text("CREATE TABLE sample_tbl (id INTEGER PRIMARY KEY)"))
        await conn.execute(text("INSERT INTO sample_tbl (id) VALUES (1)"))

    meta = MetaData()
    Table(
        "sample_tbl",
        meta,
        Column("id", Integer, primary_key=True),
        Column("py_only", String(16), nullable=False, default="py"),
        Column("with_sql_def", String(16), nullable=False, server_default=text("'ok'")),
        Column("opt_col", String(16), nullable=True),
    )
    monkeypatch.setattr(db_session.Base, "metadata", meta)

    async with db.engine.begin() as conn:
        await conn.run_sync(db_session._add_missing_columns)
        cols = {row[1]: row for row in (await conn.execute(text("PRAGMA table_info(sample_tbl)")))}
        assert "py_only" not in cols
        assert "with_sql_def" in cols
        assert cols["with_sql_def"][3] == 1  # notnull
        assert "opt_col" in cols
        val = (await conn.execute(text("SELECT with_sql_def FROM sample_tbl WHERE id=1"))).scalar()
        assert val == "ok"

    await db.dispose()


async def test_create_all_backfills_missing_indexes() -> None:
    db = _MemDatabase("sqlite+aiosqlite:///:memory:")
    # A legacy install: folder_items with old redundant single-column indexes and no composite.
    async with db.engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE folder_items ("
                "id INTEGER PRIMARY KEY, folder_id INTEGER, chat_id BIGINT, "
                "message_id BIGINT, added_at DATETIME)"
            )
        )
        await conn.execute(
            text("CREATE INDEX ix_folder_items_folder_id ON folder_items(folder_id)")
        )
        await conn.execute(text("CREATE INDEX ix_folder_items_chat_id ON folder_items(chat_id)"))
        await conn.execute(
            text("CREATE INDEX ix_folder_items_message_id ON folder_items(message_id)")
        )

    await db.create_all()

    async with db.engine.begin() as conn:
        indexes = list(await conn.execute(text("PRAGMA index_list(folder_items)")))
        plan_rows = list(
            await conn.execute(
                text(
                    "EXPLAIN QUERY PLAN "
                    "SELECT id FROM folder_items WHERE folder_id = 1 "
                    "ORDER BY added_at DESC, id DESC"
                )
            )
        )
    names = {row[1] for row in indexes}
    assert "ix_folder_items_folder_added" in names
    assert "ix_folder_items_chat_message" in names
    assert "uq_folder_chat_message" in names
    assert "ix_folder_items_folder_id" not in names
    assert "ix_folder_items_chat_id" not in names
    assert "ix_folder_items_message_id" not in names
    assert any(row[1] == "uq_folder_chat_message" and row[2] == 1 for row in indexes)

    plan_text = " ".join(str(row[-1]) for row in plan_rows)
    assert "ix_folder_items_folder_added" in plan_text
    assert "TEMP B-TREE" not in plan_text

    await db.create_all()  # idempotent
    await db.dispose()


async def test_alembic_0006_upgrade_and_downgrade(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.config import Config
    from alembic.runtime.environment import EnvironmentContext
    from alembic.script import ScriptDirectory

    db_file = tmp_path / "alembic_0006.sqlite3"
    project_root = Path(__file__).resolve().parents[1]
    cfg = Config(str(project_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(project_root / "src/corbula/db/migrations"))
    script = ScriptDirectory.from_config(cfg)
    engine = sa.create_engine(f"sqlite:///{db_file}")

    def _run(target_rev: str, *, downgrade: bool = False) -> None:
        def _fn(rev: object, _ctx: object) -> list[object]:
            return (
                script._downgrade_revs(target_rev, rev)  # type: ignore[arg-type]
                if downgrade
                else script._upgrade_revs(target_rev, rev)  # type: ignore[arg-type]
            )

        with (
            EnvironmentContext(cfg, script, fn=_fn, destination_rev=target_rev) as env,
            engine.begin() as conn,
        ):
            env.configure(connection=conn)
            with env.begin_transaction():
                env.run_migrations()

    try:
        _run("head")
        with engine.connect() as conn:
            insp = sa.inspect(conn)
            upgraded = {ix["name"] for ix in insp.get_indexes("folder_items")}
            tables_up = set(insp.get_table_names())
        assert "ix_folder_items_folder_added" in upgraded
        assert "ix_folder_items_chat_message" in upgraded
        assert "ix_folder_items_folder_id" not in upgraded
        assert "ix_folder_items_chat_id" not in upgraded
        assert "ix_folder_items_message_id" not in upgraded
        assert "item_tags" in tables_up
        assert "smart_views" in tables_up

        _run("0005_sync_wal", downgrade=True)
        with engine.connect() as conn:
            insp = sa.inspect(conn)
            downgraded = {ix["name"] for ix in insp.get_indexes("folder_items")}
            tables_down = set(insp.get_table_names())
        assert "ix_folder_items_folder_added" not in downgraded
        assert "ix_folder_items_folder_id" in downgraded
        assert "ix_folder_items_chat_id" in downgraded
        assert "ix_folder_items_message_id" in downgraded
        assert "item_tags" not in tables_down
        assert "smart_views" not in tables_down
    finally:
        engine.dispose()
