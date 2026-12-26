"""Async SQLAlchemy engine + session factory."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy import Connection, UniqueConstraint, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.schema import CreateTable

from ..config import Settings, get_settings
from .models import Base


@event.listens_for(Engine, "connect")
def _configure_sqlite(dbapi_connection: object, _record: object) -> None:
    """Per-connection SQLite PRAGMAs for the shared single-user DB.

    - ``busy_timeout=5000`` first so concurrent connections wait instead of
      failing immediately with ``SQLITE_BUSY``.
    - ``isolation_level=None`` delegates ``BEGIN`` emission to ``_do_begin`` so
      write transactions can opt into ``BEGIN IMMEDIATE`` while reads stay
      ``DEFERRED``.
    - ``foreign_keys=ON`` so deleting a folder cascades to its subfolders and
      item links.
    - ``journal_mode=WAL`` + ``synchronous=NORMAL`` so the GUI, mount callbacks,
      and sync share the DB cleanly.
    """
    dbapi_connection.isolation_level = None  # type: ignore[attr-defined]
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


@event.listens_for(Engine, "begin")
def _do_begin(conn: Connection) -> None:
    if conn.dialect.name != "sqlite":
        return
    mode = conn.get_execution_options().get("sqlite_begin_mode", "DEFERRED")
    if mode not in ("DEFERRED", "IMMEDIATE", "EXCLUSIVE"):
        mode = "DEFERRED"
    conn.exec_driver_sql(f"BEGIN {mode}")


def _add_missing_columns(conn: Connection) -> None:
    """Add any new model columns absent from existing tables safely.

    ``create_all`` never alters live tables, so a schema addition would
    otherwise break installs created before it. Non-nullable columns are only
    added when an explicit SQL ``server_default`` is defined.
    """
    inspector = inspect(conn)
    existing_tables = set(inspector.get_table_names())
    preparer = conn.dialect.identifier_preparer
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        ddl_compiler = conn.dialect.ddl_compiler(conn.dialect, CreateTable(table))
        present = {col["name"] for col in inspector.get_columns(table.name)}
        quoted_table = preparer.quote(table.name)
        for column in table.columns:
            if column.name in present:
                continue
            col_type = column.type.compile(dialect=conn.dialect)
            default_sql = (
                ddl_compiler.get_column_default_string(column)
                if column.server_default is not None
                else None
            )
            if not column.nullable and default_sql is None:
                continue  # cannot add a NOT NULL column without a SQL default
            quoted_col = preparer.quote(column.name)
            ddl = f"ALTER TABLE {quoted_table} ADD COLUMN {quoted_col} {col_type}"
            if not column.nullable and default_sql is not None:
                ddl += f" NOT NULL DEFAULT {default_sql}"
            elif default_sql is not None:
                ddl += f" DEFAULT {default_sql}"
            conn.execute(text(ddl))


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


def _table_unique_columns(inspector: object, table_name: str) -> set[tuple[str, ...]]:
    uniques: set[tuple[str, ...]] = set()
    for uc in inspector.get_unique_constraints(table_name):  # type: ignore[attr-defined]
        cols = tuple(uc.get("column_names") or ())
        if cols:
            uniques.add(cols)
    for ix in inspector.get_indexes(table_name):  # type: ignore[attr-defined]
        if ix.get("unique"):
            cols = tuple(ix.get("column_names") or ())
            if cols:
                uniques.add(cols)
    return uniques


def _add_missing_unique_constraints(conn: Connection) -> None:
    """Reconcile any UniqueConstraint missing on existing tables via unique indexes."""
    inspector = inspect(conn)
    existing_tables = set(inspector.get_table_names())
    preparer = conn.dialect.identifier_preparer
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        present_cols = {col["name"] for col in inspector.get_columns(table.name)}
        existing_uniques = _table_unique_columns(inspector, table.name)
        quoted_table = preparer.quote(table.name)
        for constraint in table.constraints:
            if not isinstance(constraint, UniqueConstraint):
                continue
            col_names = tuple(c.name for c in constraint.columns)
            if not col_names or col_names in existing_uniques:
                continue
            if not set(col_names).issubset(present_cols):
                continue
            ix_name = (
                constraint.name
                if isinstance(constraint.name, str) and constraint.name
                else f"uq_{table.name}_{'_'.join(col_names)}"
            )
            quoted_ix = preparer.quote(ix_name)
            quoted_cols = ", ".join(preparer.quote(c) for c in col_names)
            conn.execute(
                text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {quoted_ix} "
                    f"ON {quoted_table} ({quoted_cols})"
                )
            )
            existing_uniques.add(col_names)


_OBSOLETE_INDEXES: tuple[tuple[str, str], ...] = (
    ("folder_items", "ix_folder_items_folder_id"),
    ("folder_items", "ix_folder_items_chat_id"),
    ("folder_items", "ix_folder_items_message_id"),
)


def _drop_obsolete_indexes(conn: Connection) -> None:
    """Drop explicitly retired redundant indexes once replacements are in place."""
    inspector = inspect(conn)
    existing_tables = set(inspector.get_table_names())
    preparer = conn.dialect.identifier_preparer
    by_table: dict[str, set[str]] = {}
    for table_name, index_name in _OBSOLETE_INDEXES:
        if table_name not in existing_tables:
            continue
        present = by_table.get(table_name)
        if present is None:
            present = {
                name
                for ix in inspector.get_indexes(table_name)
                if isinstance((name := ix.get("name")), str)
            }
            by_table[table_name] = present
        if index_name in present:
            conn.execute(text(f"DROP INDEX IF EXISTS {preparer.quote(index_name)}"))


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
                if session.in_transaction():
                    await session.commit()
            except Exception:
                if session.in_transaction():
                    await session.rollback()
                raise

    @asynccontextmanager
    async def write_session(self) -> AsyncIterator[AsyncSession]:
        """Session backed by ``BEGIN IMMEDIATE`` so concurrent SQLite writers
        wait on ``busy_timeout`` instead of failing on mid-transaction upgrades."""
        async with self._engine.connect() as conn:
            imm_conn = await conn.execution_options(sqlite_begin_mode="IMMEDIATE")
            async with AsyncSession(bind=imm_conn, expire_on_commit=False) as session:
                try:
                    await session.begin()
                    yield session
                    if session.in_transaction():
                        await session.commit()
                except Exception:
                    if session.in_transaction():
                        await session.rollback()
                    raise

    async def create_all(self) -> None:
        """Convenience for tests / first run when Alembic is not used."""
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(_add_missing_columns)
            await conn.run_sync(_backfill_folder_uids)
            await conn.run_sync(_add_missing_indexes)
            await conn.run_sync(_add_missing_unique_constraints)
            await conn.run_sync(_drop_obsolete_indexes)

    async def dispose(self) -> None:
        await self._engine.dispose()


@lru_cache(maxsize=1)
def get_database() -> Database:
    return Database()
