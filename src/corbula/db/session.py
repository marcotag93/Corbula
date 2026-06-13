"""Async SQLAlchemy engine + session factory."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy import Connection, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ..config import Settings, get_settings
from .models import Base


@event.listens_for(Engine, "connect")
def _configure_sqlite(dbapi_connection: object, _record: object) -> None:
    """Per-connection SQLite PRAGMAs for the shared single-user DB.

    - ``foreign_keys=ON`` so deleting a folder cascades to its subfolders and
      item links (SQLite ignores ``ON DELETE CASCADE`` otherwise; stays
      symmetric with snapshot/restore).
    - ``journal_mode=WAL`` + ``synchronous=NORMAL`` so the GUI, the WinFsp mount
      callbacks, and the auto-refresh poller — which all share this DB — get
      concurrent readers alongside a writer. WAL is a persistent file-level
      setting (a no-op on ``:memory:``) and leaves ``-wal``/``-shm`` sidecars
      next to ``corbula.sqlite3``.
    """
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


def _add_missing_columns(conn: Connection) -> None:
    """Add any new nullable model columns absent from existing tables.

    ``create_all`` never alters live tables, so a schema addition would
    otherwise break installs created before it. This reconciles additive
    columns only — it never drops or rewrites anything.
    """
    inspector = inspect(conn)
    existing_tables = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        present = {col["name"] for col in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in present:
                continue
            if not column.nullable and column.default is None and column.server_default is None:
                continue  # cannot add a NOT NULL column to populated rows safely
            col_type = column.type.compile(dialect=conn.dialect)
            # Names come from SQLAlchemy model metadata (trusted), never user
            # input, so interpolating them into the DDL is safe here.
            conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {col_type}'))


def _backfill_folder_uids(conn: Connection) -> None:
    """Assign a uid to any pre-sync folder row that lacks one.

    The `uid` column was added for cross-machine sync; rows created before it
    have NULL. Each needs a distinct value, so this fills them one by one.
    """
    inspector = inspect(conn)
    if "virtual_folders" not in set(inspector.get_table_names()):
        return
    columns = {col["name"] for col in inspector.get_columns("virtual_folders")}
    if "uid" not in columns:
        return
    rows = conn.execute(text("SELECT id FROM virtual_folders WHERE uid IS NULL")).fetchall()
    for (folder_id,) in rows:
        conn.execute(
            text("UPDATE virtual_folders SET uid = :uid WHERE id = :id"),
            {"uid": uuid.uuid4().hex, "id": folder_id},
        )


def _add_missing_indexes(conn: Connection) -> None:
    """Create any model index absent from an existing table.

    ``create_all`` only builds indexes for tables it creates, so an index added
    to a model later never lands on installs whose tables already exist. This
    reconciles them additively — it never drops an index.
    """
    inspector = inspect(conn)
    existing_tables = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        present = {ix["name"] for ix in inspector.get_indexes(table.name)}
        for index in table.indexes:
            if index.name not in present:
                index.create(conn)


class Database:
    """Owns the async engine and session factory."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._engine: AsyncEngine = create_async_engine(
            self._settings.database_url,
            future=True,
            pool_pre_ping=True,
        )
        self._sessionmaker = async_sessionmaker(
            self._engine, expire_on_commit=False, class_=AsyncSession
        )

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self._sessionmaker() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def create_all(self) -> None:
        """Convenience for tests / first run when Alembic is not used."""
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(_add_missing_columns)
            await conn.run_sync(_backfill_folder_uids)
            await conn.run_sync(_add_missing_indexes)

    async def dispose(self) -> None:
        await self._engine.dispose()


@lru_cache(maxsize=1)
def get_database() -> Database:
    return Database()
