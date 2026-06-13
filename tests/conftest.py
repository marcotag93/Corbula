"""Shared pytest fixtures."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.db.models import Base
from corbula.db.session import Database


class _InMemoryDatabase(Database):
    def __init__(self, url: str) -> None:
        self._engine = create_async_engine(
            url,
            future=True,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        self._sessionmaker = async_sessionmaker(self._engine, expire_on_commit=False)
        self._settings = None  # type: ignore[assignment]


@pytest.fixture
def tmp_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    monkeypatch.setenv("CORBULA_PORT", "8765")
    from corbula import config as cfg

    cfg.get_settings.cache_clear()
    return tmp_path


@pytest_asyncio.fixture
async def db() -> AsyncIterator[Database]:
    database = _InMemoryDatabase("sqlite+aiosqlite:///:memory:")
    async with database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield database
    finally:
        await database.dispose()
